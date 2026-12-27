# colab-a100-watch

防封号 Google Colab A100 错峰自动抢卡 + 持续保活单文件守护脚本（零第三方 Python 依赖，配合官方 `google-colab-cli` 使用）。

## 为什么需要这个脚本

付费订阅 Google AI Ultra / Colab Pro+ 后，在北京时间晚间（欧美工作高峰）通过 `google-colab-cli` 申请 A100 经常返回 `HTTP 503`。如果直接写一个高频 `while true` 死循环去刷，叠加 `google-colab-cli` 源码内置的 `COLAB_CLI_ASSIGN_RETRIES=3`（每次失败默认暗中连续发送 4 次 POST 请求），非常容易触发 Google 反滥用风控（`outcome: 5` / `DENYLISTED`），连付费号都会被封。

本脚本按实战验证通过的防封策略设计：

1. **强制关闭 CLI 内置重试**：每次探测注入 `COLAB_CLI_ASSIGN_RETRIES=0`，严格只发 1 次干净请求。
2. **错峰低谷探测**：支持 `--start-after 07:00` 定时等到北京时间早上 7 点后再启动探测（避开欧美白天高峰）。
3. **礼貌随机冷却 + 双规格交替**：默认 `6–10` 分钟随机间隔，奇数轮试 `A100 --high-mem`、偶数轮试标准 `A100`。
4. **遇风控词立即熔断**：返回 `403`、`outcome: 5`、`DENYLISTED`、`suspected abusive` 等信号立刻退出并弹窗告警，绝不硬撞。
5. **抢到后自动保活 + 满载不误杀**：每 4 分钟通过 `colab exec -f` 发送轻量 `nvidia-smi` 心跳；当 A100 正在跑重任务导致 `colab exec` 超时时，自动捕获 `TimeoutExpired` 并切到非阻塞 `colab ls` / `colab sessions` 验活，既不崩进程也不误关显卡。
6. **控制信号分离 + 安全上限**：默认设置 `--max-hold-hours 6` 防止忘记关机烧光计算单元（按实测 Standard A100 约 `9.59` 计算单元/小时，空跑保活与满载计费相同），并严格区分 `STOP`（只停脚本、保留 A100）和 `RELEASE`（立刻 `colab stop` 退卡止损）。

## 前置条件

1. 已拥有可用的 Google Colab 付费订阅（Colab Pro / Pro+ / Pay-As-You-Go / Google AI Ultra）。
2. 已安装并登录官方 `google-colab-cli`（支持 macOS / Linux）：

```bash
uv tool install google-colab-cli
# 或 pip install google-colab-cli

colab login
colab usage
```

## 快速开始

### 1. 明早 07:00 自动开抢，抢到后保活（最多保活 6 小时自动退卡止损）

macOS 推荐配合 `caffeinate -is` 防止合盖或锁屏休眠中断守护进程：

```bash
caffeinate -is python3 colab_a100_watch.py \
  --start-after 07:00 \
  --min-interval-min 6 \
  --max-interval-min 10 \
  --max-attempts 48 \
  --max-hold-hours 6
```

如果你希望抢到后一直保活直到你手动退卡，把 `--max-hold-hours` 设为 `0` 并加上 `--no-release-on-ceiling`（注意估算算力点消耗）：

```bash
caffeinate -is python3 colab_a100_watch.py \
  --start-after 07:00 \
  --max-hold-hours 0 \
  --no-release-on-ceiling
```

### 2. 查看状态、接管使用与安全退卡

默认状态目录在 `~/.colab-a100-watch/`：

```bash
# 查看当前探测 / 保活状态与余额
cat ~/.colab-a100-watch/state.json

# 查看当前会话与实时费率
colab status
colab usage

# 把任务丢到抢好的 A100 上执行
colab exec -s a100-keepalive -f your_job.py

# 只停掉保活脚本，保留 A100 继续运行
touch ~/.colab-a100-watch/STOP

# 彻底释放 A100 停止计费
touch ~/.colab-a100-watch/RELEASE
```

释放完成后，务必再跑一次 `colab usage`，确认看到 `Active assignments: 0` 和 `Usage rate: 0.00/hr`。

## 让 AI 编程助手帮你自动执行（提示词模板）

如果你平时在用 Antigravity、Claude Code、Codex 等支持终端执行的 AI 编程工具，可以直接把下面这段提示词发给它，让它自己部署、跑完并汇报：

```text
请帮我在本地部署并挂起 Google Colab A100 错峰抢卡与保活任务，严格遵守以下防封和止损要求：
1. 先检查本机 `colab usage` 和 `colab sessions`，确认官方 google-colab-cli 已登录且当前没有冲突会话。
2. 下载或编写单文件守护脚本（参考 github.com/twinsshehp/colab-a100-watch 的 colab_a100_watch.py），强制注入环境变量 COLAB_CLI_ASSIGN_RETRIES=0，每次只发 1 个干净请求，禁止高频死循环。
3. 定时在北京时间明早 07:00 开始，每 6 到 10 分钟随机间隔交替探测 A100 高内存规格（--high-mem）和标准规格，最多探测 48 轮；日志里只要出现 403、outcome:5、DENYLISTED 或 abuse 相关词立刻熔断停止。
4. 抢到后立刻进入轻量保活：每 4 分钟用 `colab exec -f` 执行一次轻量脚本（注意 colab exec 不支持 -c 参数），并且必须捕获 subprocess.TimeoutExpired，在内核忙着跑任务时改用 `colab ls` 和 `colab sessions` 验活，不能把忙碌误判成掉线。
5. 设置最长保活 6 小时安全上限（到达后自动执行 colab stop 并核验 Active assignments 归零），同时支持通过 STOP 文件仅停守护、通过 RELEASE 文件主动退卡，并在抢到时发系统桌面通知。
6. macOS 下用 caffeinate -is 挂后台常驻，写明状态文件和日志路径，并把单测跑通后再告诉我结果。
```

## 费用与使用边界提醒

- **空跑保活同样按全价扣计算单元**：以实测 Standard 40GB A100 为例，实测费率为 `9.59` 计算单元/小时，哪怕 GPU 利用率是 `0%`、显存占用 `0 MiB`，每小时依然全额扣除，请勿长时间无意义挂机。
- **单次运行存在平台时长上限**：Google Colab 托管运行时有单次最长连接时长上限，长任务请做好断点保存（checkpoint）。
- **网页端不要误点「连接」**：CLI 分配的隧道 GPU 实例在 Colab 网页「管理会话」中显示为独立 GPU 会话，在空白页误点「连接」可能会额外新开一台 CPU 运行时。

## 运行测试

```bash
python3 -m unittest test_colab_a100_watch.py
```

## License

MIT
