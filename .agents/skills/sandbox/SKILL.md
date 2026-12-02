---
name: sandbox
description: >-
  当用户要求创建/查看/管理/操作 Pyromind 沙箱（sandbox/沙箱/容器/云环境）时使用。
  沙箱是平台提供的一次性 CUSTOM 无头容器（Jupyter-lab 镜像，支持挂载卷、端口映射
  与文件读取），用于实验、调试与可复现演示。本 Skill 使用 SDK 提供容器生命周期管理、
  文件操作与命令执行。数据集可用性验证、逐条起镜像跑任务验题等编排式数据处理
  任务请用 data-processing skill 的 environment-processing 处理范式（声明式
  profile + 冻结 runner），不要用本 skill 手工逐条编排数据验证。
---

# 创建与管理 Pyromind 沙箱

本 Skill 处理单个 CUSTOM 容器的实验、调试与演示。数据集逐条验题、环境依赖验证或
批量编排使用 data-processing 的 environment-processing 范式，不手工逐条操作容器。

## SDK 执行入口

使用 terminal 的 `"$PYROMIND_SDK_PYTHON"` 调用 SDK：

| 操作 | SDK 方法 |
|---|---|
| 创建、等待、暂停、删除 | `client.sandboxes.create`、`client.sandboxes.wait_for_sandbox_status`、`client.sandboxes.get_sandbox`、`client.sandboxes.pause`、`client.sandboxes.delete` |
| 读取文本或二进制文件 | `client.sandboxes.read_file` |
| 写入正文、本地文件或空文件 | `client.sandboxes.write_file` |
| 删除文件或目录 | `client.sandboxes.delete_file` |
| 执行命令、列目录、查询进程 | `client.sandboxes.exec_command_stream` |

当前列出 `sandbox_terminal` 时使用该入口执行命令，遵循当前执行环境的网络隔离。

创建保持 CUSTOM、CPU 默认 4、内存默认 CPU×2Gi。用户指定镜像优先，否则用
`PYROMIND_SANDBOX_DEFAULT_IMAGE` 的部署/集群有效默认值。挂载后使用容器内
`mount_path`，它与当前 terminal 的本地路径不同。创建后保留返回 ID，默认等
600 秒；未 running 不重复创建。运行实例先 pause 并确认状态，再删除。

创建示例使用已确认的 `sandbox_name` 和 `sandbox_image`；等待返回布尔值，
超时后保留同一 ID，不重复创建：

```python
from pyromind_sdk import PyroMindAPIClient
from pyromind_sdk.client.models import ResourceConfig, SandboxRequest, SandboxType
with PyroMindAPIClient(max_retries=0) as client:
    sandbox = client.sandboxes.create(SandboxRequest(
        name=sandbox_name, sandbox_type=SandboxType.CUSTOM, image=sandbox_image,
        resources=ResourceConfig(cpu="4", memory="8Gi"),
    ))
    print(sandbox.id, sandbox.status)
    print(client.sandboxes.wait_for_sandbox_status(
        sandbox.id, target_status="running", timeout=600))
```

读取、执行使用已确认 running 的 `sandbox_id`；`file_path`、`mount_path` 均为该容器内路径：

```python
from pyromind_sdk import PyroMindAPIClient
with PyroMindAPIClient(max_retries=0) as client:
    data = client.sandboxes.read_file(sandbox_id, file_path)
    print(data.decode("utf-8")[:2000])
    for event in client.sandboxes.exec_command_stream(
        sandbox_id, ["pwd"], cwd=mount_path, timeout=60, tty=False,
    ):
        if event.type == "exit":
            print("exit", event.returncode)
        elif event.type in {"stdout", "stderr"}:
            print(event.data)
```

命令显式设置 cwd 和超时，默认沿用 60 秒；非零退出码是失败，无 exit 的断流或超时
是结果未确认。长任务保存 PID，用后续命令查询状态和日志，不重复启动。
任务成功或失败都释放自己创建的容器，除非用户要求保留；失败时报告未释放的 ID。
删除已有实例或文件须有用户明确授权；先确认实际目标，不能把创建或读取示例顺带扩展为删除。

## Storage 文件直接落位

远端 Main 中，用户 Storage 已挂载为 `/workspace`，使用 `read` / `write` / `edit` 或
terminal 直接读取、写入和复制真实文件；复制后核对大小及 SHA-256。
进度和报告也从已知运行目录读取，按需查看
[挂载目录进度读取](../data-processing/references/storage-progress.md)。

SDK 创建的其他沙箱要单独确认其挂载；只有同一 Storage 的相同文件在目标挂载下可读，
才能直接使用目标容器内路径。未共享挂载时，用
`client.sandboxes.read_file` / `client.sandboxes.write_file` 在实际执行环境与指定沙箱间传递文件，并核对目标内容。
不要把 Main 的工作区路径当成其他沙箱或平台节点已经可读的路径。
