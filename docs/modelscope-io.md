# ModelScope IO · 命令与计划

下载和实验性同步 CLI 用法见 [README](../README.md)。独立私有仓的写入验证和边界见 [S0 记录](s0.md)。恢复与验收规则见[仓库同步与恢复](sync.md)。

ModelScope IO 是社区维护的 ModelScope 下载与仓库迁移工具。发行包与 CLI 使用 `ms-io`，Python 导入名为 `ms_io`。GitHub 仓库更名和 PyPI 发布单独处理。

## 先审阅，再执行

用 `download plan` 或 `sync plan` 生成本地 JSON，规划阶段只读远端。用 `show` 离线审阅后，可将原计划复制到另一台机器执行。`download` 和 `sync` 分别校验计划类型和执行参数。`download` 下的 `plan`、`test` 和 `sync` 下的 `plan`、`status` 在紧跟命令名时表示子命令。同名计划文件可用相对路径指定，例如 `./status`。

两种计划都可用 `-o FILE` 或 `--output FILE` 指定文件名。省略时写入当前目录，仓库 ID 中的 `/` 替换为 `__`。

| 计划 | 默认文件名 |
|---|---|
| 下载 | `{repo_type}__{repo_id}.json` |
| 同步 | `sync__{源仓ID}__to__{目标仓ID}__{plan_id前12位}.json` |

同步文件名不含协议前缀，超过 255 个 UTF-8 字节时使用 `sync__{完整plan_id}.json`。同步计划会打印实际路径。源或目标提交、范围或策略变化会改变计划 ID。恢复时保留并使用原计划。

### 下载到本地

```bash
ms-io download plan ms://Qwen/Qwen3-0.6B -o qwen.json
ms-io show qwen.json
ms-io download qwen.json --local-dir ./models/Qwen3-0.6B
```

下载也接受原有的 `Qwen/Qwen3-0.6B` 简写。沿用模型与数据集自动识别、显式类型选择、路径过滤和 IPv6 下载策略。下载目标目录及 DNS 选项属于执行环境。当前下载计划使用 master，保留旧下载计划的读取能力，缺少固定版本的旧计划必须提示其保证范围，禁止将其解释为同步计划。

### 仓库间同步（实验性）

```bash
ms-io sync plan hf://example/model ms://my-org/model-gb202 --revision gb202 --target-revision master -o gb202.json
ms-io show gb202.json
ms-io sync gb202.json --workers 1
ms-io sync status gb202.json
```

中国站通过 [Git Smart HTTP](https://git-scm.com/docs/gitprotocol-http) 读取分支引用。无需安装 Git、配置额外凭据或更改命令。网络代理需要放行同站点的 `.git/info/refs` GET。配置了 `MODELSCOPE_API_TOKEN` 时，仅向本站点发送带该令牌的 OAuth2 Basic 请求头，引用查询不携带 Cookie、不跟随跳转。其他端点沿用 REST 分支列表。发布耗时的分项说明见[核验与报告](sync.md#核验与报告)。

示例中的仓库名为占位符。同步必须显式给出两个 URI，顺序决定方向。

| 来源 | 目标 | 范围 |
|---|---|---|
| `hf://owner/repo` | `ms://owner/repo` | 首版，仅模型仓库 |
| `ms://owner/repo` | `hf://owner/repo` | 预留，首版明确拒绝 |
| 其他组合 | 任意 | 拒绝，不推断为本地上传或双向同步 |

URI 仅标识平台与仓库。拒绝凭据、查询串、片段、额外路径和路径穿越。源分支、标签或提交由 `--revision` 指定，省略时解析源默认分支。目标必须是分支，已有仓库默认使用其默认分支，新仓默认 `master`。自定义分支不存在时明确报错。计划记录解析后的非敏感站点地址，执行环境切换站点时要求重新生成计划。

## 命令契约

| 命令 | 行为 |
|---|---|
| `--version` | 打印版本后退出 |
| `download plan` / `sync plan` | 生成计划，不创建仓库、写锁、上传或推进恢复状态。同步固定源提交，下载沿用 master |
| `show PLAN` | 离线审阅下载或同步计划，显示文件清单及统计。同步计划还会列出动作、冲突和流量估算 |
| `download PLAN --local-dir DIR` | 只接受下载计划。下载到本地，默认跳过已有文件，使用 `--overwrite` 重新下载并替换 |
| `download test PLAN` | 只检查下载计划中的 raw 域名 AAAA 解析，不写文件。`--raw-dns` 可重复指定 |
| `sync PLAN` | 只接受同步计划。无锁时校验目标并开始，有锁时停止。v2 新计划重传普通 Git 文件，只有 HF LFS 文件可跳过或复用。相同计划已成功时只读复核 |
| `sync PLAN --resume` | 使用原计划接管匹配的锁，核对已提交批次后从剩余文件继续 |
| `sync PLAN --abort` | 终止这次同步，只删除匹配的锁，保留模型文件和上次成功基线 |
| `sync status PLAN` | 只读核对范围内的目标文件，输出差异、锁和成功基线状态。文件一致返回 0，有差异或证据不足返回 2 |

### 同步参数

| 参数 | 适用范围与语义 |
|---|---|
| `-o FILE` | sync plan 可选。自动命名符合 Git 忽略的 `sync__*.json`。只执行可信来源的计划 |
| `--allow-pattern`、`--ignore-pattern` | sync plan 可重复。区分大小写，目录模式以 `/` 结尾，排除优先 |
| `--overwrite-path PATH` | sync plan 可重复。仅接受冲突或首次接管时要求内容一致的精确路径，包含目标独立删除。MS 已有文件缺少 SHA-256 时不能强制覆盖 |
| `--create-private` | sync plan 记录私有建仓授权。仅带令牌且收到明确缺仓响应后规划新建，执行时复查并创建。若平台自动初始化内容则停止并要求重新规划 |
| `--license ID` | 仅配合 `--create-private` 指定建仓许可，显式值优先。省略时从固定 HF 源版本的元数据识别 |
| `--allow-batches` | sync plan 授权超预算时按计划所列批次发布，中间版本可见。默认超过单次预算即报错 |
| `--transfer-budget SIZE` | 同步执行或恢复时的源内容读取预算。所有批次、线程、内联和重试共用，按整文件预留。省略时仍遵守计划上界和重试次数限制。设为 0 时不读取非空源文件，仍允许写锁、提交和核验 |
| `--workers N`、`--timeout SEC` | 同步默认 1 个传输线程，HTTP 超时默认 60 秒。下载默认 4 个线程 |
| `--resume` | 确认旧进程已经停止后恢复。锁须与原计划和当前分支头匹配，成功接管后生成新的运行 ID |
| `--abort` | 终止并解锁，随后须重新规划。与 `--resume` 互斥，不接受传输预算或 worker 设置 |
| `--run-id RUN_ID` | 可选，仅与 `--resume` 或 `--abort` 一起使用。传入 `sync status` 中的 `lock.run_id`，若持有者已变则拒绝操作 |

`--transfer-budget` 支持非负整数字节或带 K、M、G 的十进制数，大小写均可，按 1024 进位并向下取整到字节。比如 `512K` 为 524,288 字节，`1.5G` 为 1,610,612,736 字节。恢复时按本次可用额度重新指定。

```bash
# 正常启动
ms-io sync gb202.json --transfer-budget 1.5G

# 仅在中断并确认旧进程已停、原计划仍持锁时恢复
ms-io sync gb202.json --resume --transfer-budget 512M
```

新计划自动检查符合条件的[范围外 LFS 规则追加](sync.md#数据传输与发布)。如果要保留目标仓库的规则文件，在规划时用 `--ignore-pattern .gitattributes` 或筛选要同步的文件。未排除的规则文件仍按范围内文件核验。

### 新建私有仓库的许可

```bash
ms-io sync plan hf://Qwen/Qwen3-0.6B ms://my-org/new-model --create-private -o sync__new.json
ms-io show sync__new.json
```

目标明确不存在时，规划从同一次 HF 版本查询中读取 `cardData.license` 和 `license:` 标签。只有单一、无冲突且能映射到 ModelScope 具体许可的标识才自动采用，例如 [HF 模型卡许可](https://huggingface.co/docs/hub/repositories-licenses) 中的 `apache-2.0` 对应 `Apache-2.0`。单元素列表也可识别。未声明、多许可、字段冲突、`other` 或未知标识需先核对源许可，再用 `--license ID` 指定。工具不会下载 README 或 LICENSE 推测许可，也不会默认填入 Apache-2.0。

审阅 `policy.license` 后再执行。建仓许可参与计划 ID 计算，执行时直接使用已审阅的值。已有仓库的权限和许可不变。仓库中的 LICENSE 文件仍按路径筛选和普通文件规则同步。

### 站点与凭据

执行端从当前环境读取 `HF_ENDPOINT` 和 `MODELSCOPE_ENDPOINT`，默认分别为 `https://huggingface.co` 与 `https://modelscope.cn`。两端只接受可信 HTTPS 站点。令牌随各自站点请求发送。跨域 GET 和 HEAD 不自动转发凭据，PUT 与 POST 不跟随重定向。若服务要求向单独的上传站点发送 MS 令牌，须独立核实站点后在执行环境显式设置 `MODELSCOPE_LFS_ENDPOINT`，不得从计划或签名链接推断。中国站私有仓实测值为 `https://lfs.modelscope.cn`。该配置也限定 Git LFS 下载授权可用于哪个站点的 HEAD 请求。

### 文件核验与退出码

`sync status` 只访问 MS，将目标分支当前快照与计划固定的 HF 源文件逐一对比。它不会刷新源版本、发布文件、解锁或推进成功基线。规划和查询都只读取元数据及 `.sync/` 控制文件。

```bash
ms-io sync status gb202.json
```

目标文件的大小和 SHA-256 取自 MS API。HF LFS 文件的预期摘要保存在计划中。HF 普通文件的预期摘要在上传时由源字节计算，随批次写入锁，成功后由本计划的清单提供。首次执行前、尚未完成的批次或终止后，普通文件即使同名同大小也可能列入 `unverifiable`。MS 缺少文件摘要时不会回读模型文件。

`sync status` 和 `sync PLAN` 输出 JSON。文件全部一致时 `verified=true`，退出码为 0。缺失、多出、内容不同或无法核验时仍输出报告，退出码为 2。同步中断后尚有缺失文件时也会返回 2，脚本应继续读取报告中的锁信息。执行或协议错误返回 1，命令参数错误由 argparse 返回 2。发现冲突仍可成功保存计划，执行时会在写入前拒绝。

`sync status` 中的 `baseline_recorded` 表示本计划的成功记录是否对应当前提交。`lock` 为空表示当前未见锁。有锁时，`lock.matches_plan` 表示锁与计划和目标分支头能否对应，进程是否仍在运行需另行确认。即使所有文件一致，也可能尚未提交成功记录并解锁。`target_moved` 表示目标相对计划起点的变化，`committed_batches` 无法确认时为 null，`uncommitted_blobs` 为 unknown。终止成功返回 `aborted=true`，`released` 为移除的锁持有者 ID。

同步计划固定源提交。源分支移动不影响当前执行，追踪新版本需要再次生成计划。目标发生计划外变化时停止，并报告变化路径。恢复采用[文件级续传](sync.md#文件级续传)，核对已提交批次并重新确认完整对象。未传完且仍需上传的文件从头重传。禁止静默重算计划后直接执行。

### WSL 网络

在 WSL 的 NAT 模式下，Windows 的 127.0.0.1 不能直接当作 Linux 的代理地址。本机代理允许通过宿主网关访问 10808 端口。可在 WSL 的项目目录临时运行以下只读检查。换机器时先核对端口、网络模式和可信代理地址。

```bash
(
  gateway=$(ip -4 route show default | awk 'NR == 1 {print $3}')
  test -n "$gateway" || exit 1
  unset http_proxy https_proxy HTTP_PROXY all_proxy ALL_PROXY no_proxy
  export HTTPS_PROXY="http://$gateway:10808"
  export NO_PROXY="localhost,127.0.0.1,modelscope.cn,.modelscope.cn"
  ms-io sync plan hf://Qwen/Qwen3-0.6B ms://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca --allow-pattern tokenizer.json --allow-pattern model.safetensors -o sync__proxy.json &&
  ms-io sync status sync__proxy.json
)
```

这里 HF 使用代理，MS 中国站及其子域直连。括号限制环境修改的作用域。示例要求 Linux 环境已安装 ms-io，只访问公开仓库，无需令牌。使用其他 MS 站点时应单独确认其直连域名。不要把本机网关、代理凭据或临时链接写入计划。

## 计划格式与兼容性

下载与同步共享外层字段，按 `kind` 校验各自的必填信息。以下为同步计划的最低要求。

| 字段 | 约束 |
|---|---|
| `schema_version`、`kind` | 新同步计划为 `2`、`sync`，下载计划仍为 `1`、`download`。拒绝未知版本与类型 |
| `plan_id`、`created_at` | 对决定执行行为的规范化 JSON 求 SHA-256，排除摘要自身、生成时间及派生统计。用于标识与检错，不提供签名认证 |
| `source` | URI、站点、仓库类型、用户引用、固定提交 |
| `target` | 同步目标 URI、站点、分支、预期可见性、起始提交或明确的待创建状态 |
| `scope`、`policy` | 路径过滤、冲突策略、建仓授权与许可、LFS 规则追加许可和发布批次策略 |
| `files` | 相对路径、源和当前目标的大小、摘要、来源与存储类型，历史基线、目标存储策略、传输与发布动作、批次、原因 |
| `summary` | 逻辑变化量、预计读取与上传量、复用量、未确定数量和字节上界 |

使用 UTF-8 JSON，路径以仓库根为基准，区分大小写。沿用 `--allow-pattern` 和 `--ignore-pattern`，排除优先。计算摘要前按路径排序并使用确定性序列化，拒绝重复键、重复路径和文件目录冲突。执行前复算摘要并校验动作与统计，任何扩大写入范围的变化都要重新审阅。

v2 按 `files[].source.storage` 区分 HF Git 与 LFS。`files[].storage` 表示 MS 目标存储方式。普通文件记录 Git 对象 ID、大小及 `sha256=null`，仅在执行时计算其原始内容摘要。首次接管同名同大小的普通文件时，`require_match=true` 要求读取的源字节与已审阅的目标摘要一致。计划 ID 绑定这项约束。

`logical_bytes` 累计所有未跳过的源文件字节，包含阻断与冲突项。两个 `*_upper_bytes` 仅估算首轮模型原始字节，不含 Base64、JSON、控制文件和重试。普通文件按完整读取计入上界，即使大小和目标完全相同。HF LFS 对象在协商前按完整传输估算，相同对象后续引用计入 `reuse_bytes`。计划动作 `UNKNOWN` 在协商后记为 `TRANSFER` 或 `REUSE`。计划中的 `target.prior_state` 和 `target.outside` 分别绑定旧基线和范围外文件元数据。

同步 v1 仍可离线审阅、执行、恢复和终止，保留原计划 ID、动作、批次及预算。旧计划可能已包含普通文件摘要，允许沿用已审阅的跳过决定。核验统一依赖 MS API。要应用新策略，请在处理完已有锁后重新规划。

运行时限额可小于计划估算。每次读取 HF 文件前，在所有线程间共同预留该文件的原始字节数。HF LFS 对象在读取前已确认可复用时不占用预算。HF 普通文件即使随后由 MS 引用已有对象也计入预算，从暂存文件重试 PUT 不重复计费。失败或中途断开后保留该次预留，防止并发重试超额。预算不足会停止，已有锁和已提交的批次保留。跨进程接管使用新的限额，使用者需按剩余流量指定。调整该选项不改变计划 ID。

计划不包含令牌、临时签名 URL、运行进度或机器专属缓存路径。凭据从执行环境读取，兼容 `MODELSCOPE_API_TOKEN`、`HUGGINGFACE_API_TOKEN` 和 `HF_TOKEN`。不同站点隔离凭据，跨域跳转不得自动转发令牌。并发、超时和缓冲预算不影响计划身份。

## 实现边界

沿用 Python、uv 和现有下载模块。共享平台访问、路径过滤、摘要和计划读写。下载执行器负责本地文件与 IPv6，仓库同步执行器负责远端发布。差异计算只消费快照与策略，可离线测试。首版不引入 SQLite、常驻服务或通用存储插件系统。
