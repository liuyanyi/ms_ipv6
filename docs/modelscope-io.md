# ModelScope IO · 命令与计划

下载和实验性同步 CLI 用法见 [README](../README.md)。独立私有仓的写入验证和边界见 [S0 记录](s0.md)。恢复与验收规则见[仓库同步与恢复](sync.md)。

ModelScope IO 是社区维护的 ModelScope 下载与仓库迁移工具。发行包与 CLI 使用 `ms-io`，Python 导入名为 `ms_io`。GitHub 仓库更名和 PyPI 发布单独处理。

## 先审阅，再执行

生成计划只读取远端信息，唯一输出是用户指定的本地计划和摘要。允许在工作站审阅后复制 JSON 到 VPS 执行。

### 下载到本地

```bash
ms-io plan download ms://Qwen/Qwen3-0.6B -o qwen.json
ms-io show qwen.json
ms-io apply qwen.json --local-dir ./models/Qwen3-0.6B
```

下载也接受原有的 `Qwen/Qwen3-0.6B` 简写。沿用模型与数据集自动识别、显式类型选择、路径过滤和 IPv6 下载策略。下载目标目录及 DNS 选项属于执行环境。当前下载计划使用 master，保留旧下载计划的读取能力，缺少固定版本的旧计划必须提示其保证范围，禁止将其解释为同步计划。

### 仓库间同步（实验性）

```bash
ms-io plan sync hf://example/model ms://my-org/model-gb202 \
  --revision gb202 --target-revision master -o gb202.json
ms-io show gb202.json
ms-io apply gb202.json --single-writer --workers 1
ms-io status gb202.json
ms-io verify gb202.json
```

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
| `plan download` / `plan sync` | 生成计划，不创建仓库、写锁、上传或推进恢复状态。同步固定源提交，下载沿用 master |
| `show` | 离线显示版本、范围、逐路径动作及原因、冲突和流量估算 |
| `apply` | 按计划类型选择执行器，复查前置条件，执行并核验。重复执行同一计划时对账恢复 |
| `status` | 只读查询当前进度，无法确认的进度显示为未知 |
| `verify` | 只读核验计划对应的目标内容，输出差异，不写入成功基线 |

### 同步参数

| 参数 | 适用范围与语义 |
|---|---|
| `-o FILE` | plan sync 必填。建议使用 Git 忽略的 `sync__*.json`。只执行可信来源的计划 |
| `--allow-pattern`、`--ignore-pattern` | plan sync 可重复。区分大小写，目录模式以 `/` 结尾，排除优先 |
| `--overwrite-path PATH` | plan sync 可重复。仅接受当前确认为冲突的精确路径，包含目标独立删除。缺少摘要时不能强制覆盖 |
| `--create-private --license ID` | plan sync 记录建仓授权和许可标识。只在带令牌且收到明确缺仓响应后规划新建。apply 再查后创建，若平台自动初始化了内容则停止并要求重新规划。已有仓不更改许可或权限 |
| `--allow-lfs-attributes` | 仅限已有目标且 .gitattributes 在同步范围外。允许平台为本批 LFS 路径精确追加规则，默认关闭。原有内容变动、删除、通配规则或其他路径仍会阻断执行 |
| `--allow-batches` | plan sync 授权超预算时按计划所列批次发布，中间版本可见。默认超过单次预算即报错 |
| `--hash-budget BYTES` | plan sync、apply、verify 每次调用默认 16 MiB。按小文件优先补算，规划时两端共用，执行时前置复查和最终核验共用。只限制可选的摘要补算，不限制正常同步传输、API 元数据或控制文件 |
| `--transfer-budget BYTES` | 仅用于同步 apply。按整文件预留本进程的模型传输读取量，包含内联、所有批次、所有 worker 和重试。默认沿用首轮计划上界和重试次数限制。设为 0 时，非空文件必须能跳过或复用。仍允许写锁、提交和核验 |
| `--rehash` | verify 从目标固定提交重新读取文件并计算 SHA-256，预算不足则报告 unverifiable。大文件复算前须规划流量 |
| `--single-writer` | 同步 apply 必填。确认本进程独占目标分支的写入，可在进程内并行传文件。当前 HTTP 接口无法原子地检查分支头并提交 |
| `--workers N`、`--timeout SEC` | 同步默认 1 个传输线程，HTTP 超时默认 60 秒。下载默认 4 个线程 |
| `--take-over RUN_ID` | apply 接管相同计划。先从 status 的 `lock.run_id` 取得持有者标识并确认旧进程已停止 |
| `--release-lock RUN_ID` | apply 显式放弃该次运行，仅删除核对过的本计划的锁，不回滚文件或推进基线。与接管互斥，释放后重新规划 |

执行端从当前环境读取 `HF_ENDPOINT` 和 `MODELSCOPE_ENDPOINT`，默认分别为 `https://huggingface.co` 与 `https://modelscope.cn`。两端只接受可信 HTTPS 站点。令牌随各自站点请求发送。跨域 GET 和 HEAD 不自动转发凭据，PUT 与 POST 不跟随重定向。若服务要求向单独的上传站点发送 MS 令牌，须独立核实站点后在执行环境显式设置 `MODELSCOPE_LFS_ENDPOINT`，不得从计划或签名链接推断。中国站私有仓实测值为 `https://lfs.modelscope.cn`。该配置也限定 Git LFS 下载授权可用于哪个站点的 HEAD 请求。

status、verify 和同步 apply 输出 JSON。status 的 `committed_batches` 以最后一次匹配的锁或成功记录为证，无法确认时为 null；`uncommitted_blobs` 为 unknown。verify 只判断当前固定目标快照与计划源范围是否一致，`target_moved` 表示相对计划起点的变化，`baseline_recorded` 另列。apply 和 verify 的严格差异返回 2，执行或协议错误返回 1，命令参数错误由 argparse 返回 2。发现冲突仍可成功保存计划，apply 会在写入前拒绝。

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
  ms-io plan sync hf://Qwen/Qwen3-0.6B ms://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca --allow-pattern LICENSE --allow-pattern config.json --hash-budget 16384 -o sync__proxy.json &&
  ms-io verify sync__proxy.json --rehash --hash-budget 16384
)
```

这里 HF 使用代理，MS 中国站及其子域直连。括号限制环境修改的作用域。示例要求 Linux 环境已安装 ms-io，只访问公开仓库，无需令牌。使用其他 MS 站点时应单独确认其直连域名。不要把本机网关、代理凭据或临时链接写入计划。

## Plan v1

下载与同步共享外层字段，按 `kind` 校验各自的必填信息。以下为同步计划的最低要求。

| 字段 | 约束 |
|---|---|
| `schema_version`、`kind` | 首版为 1，类型为 `download` 或 `sync`。拒绝未知版本与类型 |
| `plan_id`、`created_at` | 对决定执行行为的规范化 JSON 求 SHA-256，排除摘要自身、生成时间及派生统计。用于标识与检错，不提供签名认证 |
| `source` | URI、站点、仓库类型、用户引用、固定提交 |
| `target` | 同步目标 URI、站点、分支、预期可见性、起始提交或明确的待创建状态 |
| `scope`、`policy` | 路径过滤、冲突策略、建仓授权与许可、LFS 规则追加许可和发布批次策略 |
| `files` | 相对路径、源和当前目标的大小、摘要、来源与存储类型，历史基线、目标存储策略、传输与发布动作、批次、原因 |
| `summary` | 逻辑变化量、预计读取与上传量、复用量、未确定数量和字节上界 |

使用 UTF-8 JSON，路径以仓库根为基准，区分大小写。沿用 `--allow-pattern` 和 `--ignore-pattern`，排除优先。计算摘要前按路径排序并使用确定性序列化，拒绝重复键、重复路径和文件目录冲突。执行前复算摘要并校验动作与统计，任何扩大写入范围的变化都要重新审阅。

同步的 `logical_bytes` 累计相对当前目标尚未匹配的源文件字节，包含阻断与冲突项。两个 `*_upper_bytes` 仅估算首轮模型原始字节，不含 Base64、JSON、状态文件、补算和重试。未协商的 LFS 对象按完整传输估算，相同对象后续引用计入 `reuse_bytes`。计划动作 UNKNOWN 由 apply 协商后在 `transfers` 中记录为 TRANSFER 或 REUSE。计划中的 `target.prior_state` 和 `target.outside` 分别绑定旧基线和范围外文件元数据。

运行时限额可小于计划估算。发起 PUT 或内联读取前，在所有线程间共同预留该文件的原始字节数。协商确认复用时不占用预算。失败或中途断开后保留该次预留，防止并发重试超额。预算不足会停止，已有锁和已提交的批次保留。跨进程接管使用新的限额，使用者需按剩余流量指定。调整该选项不改变计划 ID。

计划不包含令牌、临时签名 URL、运行进度或机器专属缓存路径。凭据从执行环境读取，兼容 `MODELSCOPE_API_TOKEN`、`HUGGINGFACE_API_TOKEN` 和 `HF_TOKEN`。不同站点隔离凭据，跨域跳转不得自动转发令牌。并发、超时和缓冲预算不影响计划身份。

## 实现边界

沿用 Python、uv 和现有下载模块。共享平台访问、路径过滤、摘要和计划读写。下载执行器负责本地文件与 IPv6，仓库同步执行器负责远端发布。差异计算只消费快照与策略，可离线测试。首版不引入 SQLite、常驻服务或通用存储插件系统。
