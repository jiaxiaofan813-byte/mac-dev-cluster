# Mac Dev Cluster

Run iOS builds and Simulator jobs across two Macs while coding with multiple AI agents. Submit the working tree as it exists now, including uncommitted changes, and collect the results on the coordinator Mac.

用家里的两台 Mac 分担 iOS 构建和模拟器任务，让 Codex 和 Claude Code 可以继续并行开发不同的 App。

## 为什么做这个项目

- **两台模拟器会让 16 GB Mac mini 失去响应。** 在我的开发环境里，两个 Agent 同时启动模拟器时，整台 mini 往往会卡到两个任务都无法继续。家里还有一台 MacBook Pro。我希望把重任务分到两台机器，每台起步只允许一个重任务，保留笔记本的日常使用能力。
- **两个 AI 工具的额度窗口让串行开发成本更高。** 我目前用 ChatGPT Plus 和 Claude Pro。在我的实际使用中，两边都有大约五小时的额度窗口。窗口刷新后，我通常会同时推进几个独立的 App，把有限的时间用在修改、测试和复查上。项目按这个工作节奏设计，调度器本身无需读取订阅额度，也无需依赖固定的重置规则。
- **验证需要针对 Agent 刚改完的版本。** 一次视觉调整可能还没有 commit。任务发出时把文件固定下来，Agent 就可以继续写代码，远端测试和回传的截图仍对应原来的版本。

## 工作方式

Mac mini 保存队列和输入快照。两台 Mac 上的执行端按能力领取任务，在独立目录还原输入，运行 Xcode 工具，再把截图和日志送回协调机。相同能力的空闲节点按先到先得领取。队列记录每次执行的归属，节点失联时通过租约识别中断。

| 能力 | 当前状态 |
|---|---|
| 采集未提交改动和新增文件 | 已实现，覆盖工作区当前内容、删除和常见凭据路径过滤 |
| 持久队列、节点独占、失联标记 | 已实现，通过自动化测试 |
| SSH 领任务、远端编译及截图回传 | 在真实 Mac mini 和 MacBook Pro 上跑通过一次 |
| Xcode 测试入口与结果包 | 已实现，实机测试套件仍待验收 |
| 登录后自动接单、实时进度、Codex 与 Claude Code 接入 | 待实现和验收 |
| 双机同时跑不同 App、笔记本离线自动降级 | 调度逻辑已有测试，两台真实机器的并行和降级仍待验收 |

实机试跑中，mini 提交了约 97 MiB 的源码快照，MacBook Pro 领取任务，在 iPad 模拟器启动 App 并把首页截图与构建日志传回。提交到结果约 3 分 41 秒，包含人工建立试跑连接的时间。试跑期间终端只在结尾输出结果，这暴露了实时进度显示的需求。

## 本地演示

需要 Python 3.9 或更新版本和 Git。在仓库根目录运行：

```sh
python3 cluster.py demo
```

演示只使用临时 Git 仓库和模拟任务。它先提交文件，再修改源文件，最后核对执行端看到的仍是提交瞬间的内容。演示无需 Xcode 或第二台 Mac。

运行测试：

```sh
python3 -m unittest -v
```

真实 Apple 任务需要 macOS、Xcode 和匹配的 iOS 模拟器运行环境。远程执行还需单独准备 SSH 认证。命令和当前限制见[原型使用说明](docs/usage.md)。

## 日常使用的验收标准

在 mini 上选中 App，对 Codex 或 Claude Code 说“改完在 iPad 上跑一下，给我截图”。用户留在原来的对话里，能看到排队原因、执行进度和最终截图。MacBook 登录后在后台等待任务，在可用时接单。MacBook 不可用时，mini 可以继续处理它支持的任务，每台机器同一时间只执行一个重任务。

首次安装可以需要机器所有者确认 macOS 权限。每次开发再把命令复制到 MacBook、手动建连接或启动执行端，都算验收未通过。
