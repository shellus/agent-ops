# agy 会话控制

用 `scripts/agy_ctl.py` 调用 Antigravity CLI（`agy`）：启动、续轮、转向、打断和等待会话。命令形状、退出码和看门狗与 [Codex 会话控制](codex-control.md) 一致，派活、等待、验收流程照用；差异见下文。

不要通过 Codex 的自定义 provider 转接 agy 模型派活：那条路径的模型没有 Codex 元数据，会套用 Codex 基础指令，也受该 provider 上游的共享额度限制。直接调用 agy 时模型、系统提示词和工具集都是 agy 原生的。

## 架构

- agy 没有持有轮次的常驻 daemon。每一轮都是一个脱离调用方的 `agy --print` 后台进程，使用 stream-json 输入输出：任务包作为一条 NDJSON 消息从 stdin 传入，不受命令行长度和引号限制；事件写入 `~/.agy_ctl/runs/<run>/events.jsonl`。可用 `AGY_CTL_HOME` 改变状态目录。
- 客户端退出不影响正在运行的轮次。下一轮用 `--conversation <id>` 续接，上下文由 agy 自己保存在 `~/.gemini/antigravity-cli/conversations/`。
- 脚本调用 PATH 上的 `agy`；本机如用 shim 为 agy 单独注入代理，就会经过该 shim。
- 始终带 `--dangerously-skip-permissions`（init 中权限模式为 `always-proceed`）。不带时为 `request-review`：print 模式无法询问，需要权限的命令会被自动拒绝、模型随即放弃，agy 仍报 SUCCESS 并给出空回复，只在结果的 `denied_actions` 中体现。脚本把带 `denied_actions` 的结果按 failed（退出码 2）处理，并在回复后列出被拒动作；工具步骤的 ERROR 也写入事件日志。
- 用户可用 `agy --conversation <id>` 进入交互界面审阅或接手。接手前先 `interrupt`，避免两个进程同时写同一会话。

## 命令

```bash
python <skill-dir>/scripts/agy_ctl.py start --cwd <repo> --name <标题> --file prompt.md
python <skill-dir>/scripts/agy_ctl.py send <conversation> --file prompt.md
python <skill-dir>/scripts/agy_ctl.py steer <conversation> --file prompt.md     # 打断当前轮，再以新提示开新一轮
python <skill-dir>/scripts/agy_ctl.py interrupt <conversation>
python <skill-dir>/scripts/agy_ctl.py wait <conversation> --idle 300 --log run.log
python <skill-dir>/scripts/agy_ctl.py status <conversation>
python <skill-dir>/scripts/agy_ctl.py list --cwd <repo>
```

- 默认不传 `--model`、`--effort`，使用 agy 自己的默认模型，与用户在命令行直接运行 agy 一致；只有用户当次指定模型时才传，取值见 `agy models`。`send` 和 `steer` 未显式传入时，沿用上一轮的模型、强度和 cwd。
- `start`/`send`/`steer` 返回前会等 agy 报出 conversation ID，之后立即返回；加 `--wait` 等同于随后执行 `wait`。
- `send` 遇到运行中的轮次会拒绝。对未知 ID，agy 只打印警告并新建会话，所以脚本先核对会话存在才续接。
- `--name` 只记在 agy_ctl 的本地记录里，供 `list` 展示；agy 自己不显示这个标题。`list` 只列出经 agy_ctl 启动的会话。

## 与 Codex 的差异

| 项目 | Codex（codex_ctl） | agy（agy_ctl） |
|---|---|---|
| steer | 运行中追加内容，下一步就采纳 | agy 不支持在轮次中途注入，运行中再发的消息只会排到这一轮结束后。因此 steer 实现为“结束进程树 + 新开一轮”。新提示要写成能独立执行的完整指令，例如“继续原任务，并改为……” |
| interrupt | 只结束模型轮次，已启动的命令继续运行 | 结束整个进程树，包括它启动的构建、部署和长命令；会话本身保留，可继续 `send` |
| 过载 | 收到 overloaded 后打断，退出码 4 | agy 自己结束该轮，结果错误含 429、503、resource exhausted、no capacity、high traffic、quota、rate limit、overloaded 时退出码 4，处理方式与 Codex 相同：停止调度并汇报，不自动重试 |
| 失败 | 轮次状态 failed | 进程在没有输出 result 时退出也算 failed，`wait` 会输出 stderr 末尾 |

退出码与 Codex 相同：0 completed、1 调用错误、2 failed、3 interrupted、4 上游过载、5 `--timeout` 到期、6 `--idle` 无事件。

## 等待

与 Codex 相同：用当前平台的后台执行能力运行 `wait --idle 300 --log run.log`，不要轮询 `status`。退出码 6 时读日志末尾判断是卡住还是长命令在静默运行，需要时 `steer`，然后重新 `wait`。`wait` 每次都从本轮开头回放事件，日志里的时间戳是读到事件的时间，不是事件实际发生的时间。

## 远程机器

`ssh <host> python3 <远程 skill-dir>/scripts/agy_ctl.py ...`（Windows 主机用 `python`，见 [Codex 会话控制](codex-control.md#远程机器)）；远程机器需已安装并登录 agy，cwd 和 prompt 文件都用远程路径。

Windows 主机上 agy 的登录令牌存放在凭据管理器中，SSH 公钥登录的会话访问不到凭据管理器，agy 会要求重新登录，在 SSH 里登录也无法保存。脚本检测到 `SSH_CONNECTION` 后，会通过一次性的交互计划任务（`schtasks /it`）在桌面登录会话中启动该轮，再删除任务，其余命令不变。因此该 Windows 用户必须保持登录状态，锁屏可以，注销不行；否则 `start`/`send` 在 30 秒后报错。
