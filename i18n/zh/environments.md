# 环境管理与本地存储

NERV 通过 uv 管理独立的 Python 虚拟环境。安装组件不会向系统 Python、Conda 环境或
LeRobot 训练环境安装软件包。使用 `nerv` 时，无需手动激活虚拟环境。

## NERV 安装哪些内容

发布安装器获取托管的 CPython 解释器和 uv，再由 uv 创建标准 Python 虚拟环境（venv）。
环境不加载系统 site-packages，各自拥有 Python 可执行文件和软件包目录。启动器根据保存的
绝对路径选择当前主程序；Runtime 通过自己的安装记录选择解释器。

| 环境 | 用途 |
|---|---|
| 主程序 | Project 控制台、MCP 连接、任务管理及可选机器人决策服务 |
| SO-101 Runtime | 按需安装 LeRobot、Feetech 和 ACT 推理依赖 |
| 仿真 | 按需安装仿真依赖和场景资源 |

ACT 策略共用兼容的 SO-101 Runtime，不为每个 checkpoint 重复创建环境。训练在 NERV
之外完成。后续 VLA 支持需要对应适配器和依赖检查，目前不安装任意 VLA 环境。

## 文件保存在哪里

默认根目录是 `~/.nerv`，Windows 上同样是用户主目录中的 `.nerv`。显式设置 `NERV_HOME`
可以选择其他根目录。“设置 → 系统与安装”和组件卡片中的“安装位置”显示当前实例实际使用的
根目录或环境路径。

| 相对路径 | 内容 |
|---|---|
| `envs/host/` | 按版本保存的主程序环境 |
| `envs/<component>/` | 各组件的独立环境 |
| `python/`、`bin/`、`bootstrap/` | 托管 Python、安装工具和启动入口 |
| `.cache/downloads/`、`.cache/releases/`、`.cache/uv/` | 下载记录、校验后的文件、发布资源和 uv 缓存 |
| `active.json`、`previous.json`、`runtimes/` | 当前主程序、回滚指向和组件安装记录 |
| `projects/`、`memory/`、`devices/`、`schemes/`、`artifacts/` | Project、运行与事件历史、设备配置、控制方案和策略引用 |
| `credentials.json`、`vlm.json` | 私有凭据和模型设置 |
| `backups/` | 更新恢复快照 |

导入的模型目录和外部标定文件仍保留在原位置，NERV 保存其引用。删除 `.nerv` 不会删除这些
外部文件，但会删除 NERV 的配置和历史记录。清理前应先备份用户数据。

## 安装、更新和修复

NERV 根据主机系统和计算方案选择兼容发布清单，下载并校验文件，再创建新环境。依赖和
Runtime 检查通过后才启用。当前完整下载计划使用已校验的本地 wheel 安装，不在安装阶段
联网解析依赖。失败后可以复用缓存；服务器支持时，中断的文件可以继续下载。

组件安装和修复从组件页面操作。退出 NERV 后，使用 `nerv update` 更新，使用 `nerv rollback`
回滚。旧环境可能仍承担回滚用途，不能仅因出现新目录就删除。不要手动移动 venv 目录：解释器
链接和启动脚本可能含有绝对路径。更换根目录时，需要在目标位置重建环境，并在备份验证后迁移
用户数据、更新 Runtime 引用。

回滚会一起恢复与旧版本兼容的配置和历史。较新的 Project、事件历史和迁移记录保存在操作结果报告的恢复目录中。返回新版本时需要保留这个目录；密钥留在原位。

## 隔离的边界

虚拟环境隔离 Python 软件包，不是 Docker 容器、虚拟机或安全沙箱。NERV 仍以当前账户的文件
权限运行。USB 设备、相机、显存、端口和系统驱动由整台电脑共享。连接设备前，需要退出占用它
的其他程序。虚拟环境不能自动处理操作系统权限、显卡驱动或 WSL 的 USB 透传。

安装版主程序通过 Python 隔离模式启动，避免从工作目录或继承的 `PYTHONPATH` 加载模块。
Runtime 使用明确选择的解释器和经过筛选的进程环境。用户自行选择的外部适配器仍需单独检查
兼容性。

## 本地源码开发（仓库外隔离）

自 0.9.9 起，安装版 `nerv` 统一使用单一主目录 `NERV_HOME`（默认 `~/.nerv`），旧 `nerv preview`／`profiles/preview` 渠道已退役。开发者运行 `python3 -B scripts/dev.py`，其 Python 虚拟环境、前端影子目录与开发数据全部隔离保存在 `~/.nerv/dev/{venv,frontend,home}`，不修改已安装发行版，也不在 Git 源码目录产生缓存。

开发源码、构建工具和安装包的关系见[开发目录与安装环境](guides/development-and-installation.md)。

## 检查闲置环境

`nerv env list` 展示安装收据与引用，`nerv env doctor` 检查解释器和模块，不连接设备。
`nerv env prune` 只预览有明确安装收据、且没有被使用的环境及其占用空间。
当前版本、回滚版本、运行中进程引用、用户数据、资产、缓存和构建工具都不会被列为清理目标。

检查预览后，退出 NERV Host，再用 `nerv env prune --confirmation <fingerprint>`
提交该预览的指纹。引用变化后原指纹失效，安装记录不完整时停止清理。
缺少受管理身份的早期环境继续保留，需要另外核对迁移范围。

删除中断后的目录会出现在维护报告中，即使安装收据已经被删除也不会隐藏。
先查看对应日志，恢复或修复受影响的环境，再处理后续清理。
这个命令不会据此删除其他目录或其他项目的环境。

## 诊断与遗留目录

运行 `nerv doctor` 可检查当前环境、活跃租约及可能残留的旧版 `profiles/preview` 目录（不会自动删除用户历史数据）。发布候选由 `python3 -B scripts/ci_managed.py` 在独立构建工作区中生成和验证。
