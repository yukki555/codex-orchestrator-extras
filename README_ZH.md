<div align="center">

# Codex Orchestrator Extras

**面向 [Codex Orchestrator](https://github.com/yukki555/codex-orchestrator) 的模块化伴生插件、云端批处理适配器、集群运维守护与存储治理工具集**

[![Compatible](https://img.shields.io/badge/codex--orchestrator-v4.5%2B-3B82F6?style=flat-square)](https://github.com/yukki555/codex-orchestrator)
[![Components](https://img.shields.io/badge/plugins%202%20%7C%20skills%202%20%7C%20ops%203-0F172A?style=flat-square)](#组件矩阵)
[![Installer](https://img.shields.io/badge/install-模块化软链安装-10B981?style=flat-square)](#按需安装)
[![License](https://img.shields.io/badge/license-MIT-6366F1?style=flat-square)](./LICENSE)

[English](./README.md) | **简体中文**

[定位与边界](#定位与设计边界) | [协同架构](#生态协同架构) | [组件矩阵](#组件矩阵) | [按需安装](#按需安装) | [配置隔离](#配置与密钥边界) | [验证测试](#验证与测试) | [目录结构](#仓库目录结构)

</div>

---

## 定位与设计边界

[**Codex Orchestrator**](https://github.com/yukki555/codex-orchestrator) 主仓坚持**零第三方 Python 依赖、云厂商无关、单插件直接 `git clone` 安装**的设计底线。

但在真实的长周期科研与多机 GPU/PPU 工程中，还需要一整套外围配套设施来补齐端到端闭环：大文件与结构化数据的有界降噪读取、`/handoff` 长链会话的自动整理与日报、阿里云 PAI DLC/DSW 控制面与 `/dispatch` 适配器、DSW 动态 IP 同步与防回收保活、SSH 主机注册管理，以及百万级共享存储（CPFS/POSIX/OSS）的盘点与安全分片归档。

**`codex-orchestrator-extras`** 将这些外围能力收口在一个模块化伴生仓库中，并通过零依赖的 `install.sh` 支持**按角色组合或单模块软链安装**，既让主仓保持纯粹，又能一条命令复现整套本地与集群工具链。

> [!NOTE]
> 所有组件均相互解耦、可按需单独启用。仓库中**不包含任何真实内网 IP、实例 ID、云账号密钥或个人目录路径**，运行时配置全部隔离在仓库之外。

---

## 生态协同架构

```mermaid
flowchart LR
    subgraph Local["本地上下文与会话治理"]
        LT["plugins/local-toolkit\nag-peek / local-reader"]
        CO["skills/conversation-organizer\nconv_curator / 定时 Sidecar"]
    end

    CORE["codex-orchestrator (主仓 v4.5+)\nHooks / /impl / /dag / /dispatch / /handoff"]

    subgraph Cloud["云端适配、集群运维与存储治理"]
        PAI["skills/aliyun-pai\npai_ctl / pai_dlc_adapter"]
        WD["ops/dsw-watchdog + dsw-cpu-keepalive\n智能自启 / 动态 IP 同步 / 防回收保活"]
        SSH["ops/codex-ssh-manager\n交互式 SSH 主机管理向导"]
        SA["plugins/storage-audit\nCPFS/POSIX 盘点 / DuckDB / ossfs2 安全归档"]
    end

    LT -->|"配合 codex-read-guard 降噪"| CORE
    CORE -->|"/handoff 接力链与记录"| CO
    CORE -->|"/dispatch batch_cli Protocol v1"| PAI
    WD -->|"自动刷新 AGENTS.md 与 dsw_ssh_profile.json"| CORE
    SSH -->|"管理 ~/.ssh/config 主机别名"| CORE
    SA -.->|"盘点与归档多机训练产物"| Cloud
```

---

## 组件矩阵

| 分层 | 组件 | 形态 | 与 `codex-orchestrator` 的配合点 | 额外依赖 | 文档 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **读写降噪** | **`local-toolkit`** (`ag-peek`) | Antigravity 插件 + CLI | 配合 `codex-read-guard`，提供有界代码大纲、行切片、检索与 Parquet/CSV/JSONL 预览 | `rg`、`fd`、`duckdb`、`ast-grep`（可选） | [README](./plugins/local-toolkit/README.md) |
| **会话生命周期** | **`conversation-organizer`** | Antigravity 技能 + Sidecar | 承接 `/handoff` 接力链，自动修复标题漂移、打标、无损归档并输出 24 小时进展日报 | Python 3.9+ 标准库 | [README](./skills/conversation-organizer/README.md) |
| **云端批处理适配** | **`aliyun-pai`** (`pai_ctl` / `pai_dlc_adapter`) | Antigravity 技能 + 适配器 | 为 `/dispatch` 提供 Protocol v1 `batch_cli` 适配器，以及免远端安装的 PAI DSW/DLC 运维 CLI | 远端网关需 Aliyun SDK（本机纯标准库） | [README](./skills/aliyun-pai/README.md) |
| **节点自愈与同步** | **`dsw-watchdog`** | 守护进程 + `launchd` 同步 | 为 `/dispatch` 与 `remote-runner` 提供智能配额自启、固定公钥 SSH 配置与 `AGENTS.md` 动态 IP 同步 | 网关需 Aliyun SDK（本机同步纯标准库） | [README](./ops/dsw-watchdog/README.md) |
| **防空闲回收** | **`dsw-cpu-keepalive`** | Linux 守护进程 (`tmux`) | 零设备侵入保持 PAI DSW 存活，监测到训练/PPU 占用或高外部 CPU 自动退避 | Linux + Python 3.10+ 标准库 | [README](./ops/dsw-cpu-keepalive/README.md) |
| **SSH 连接管理** | **`codex-ssh-manager`** | Zsh 交互式 CLI | 管理 SSH 主机注册表、配置备份与 `~/.ssh/config` 别名 | `zsh`、OpenSSH | [README](./ops/codex-ssh-manager/README.md) |
| **存储容量治理** | **`storage-audit`** (`cpfs-audit`) | Antigravity 插件 + CLI | 面向多机训练产物的千万级 CPFS/POSIX 盘点、DuckDB 报表、OSS 清单分析与 `ossfs2` 安全分片归档 | Python 3.9+ 标准库；出报表需 DuckDB CLI | [README](./plugins/storage-audit/README.md) |

---

## 按需安装

将仓库克隆到本地任意目录（例如 `~/tools/codex-orchestrator-extras`）：

```bash
git clone https://github.com/yukki555/codex-orchestrator-extras.git \
  ~/tools/codex-orchestrator-extras
cd ~/tools/codex-orchestrator-extras
```

先查看所有可选组件与预设组合：

```bash
./install.sh --list
```

### 方式 1：按场景组合一键安装

| 预设 Profile | 包含组件 | 适用场景 |
| :--- | :--- | :--- |
| **`local`** | `local-toolkit`, `conversation-organizer` | 仅本机使用 Antigravity + Codex 开发 |
| **`cluster`** | `local` + `codex-ssh-manager`, `storage-audit` | 多机 SSH GPU 集群 + 共享 POSIX/CPFS 存储 |
| **`pai`** / **`all`** | `cluster` + `aliyun-pai`, `dsw-watchdog`, `dsw-cpu-keepalive` | 阿里云 PAI DSW + DLC 混合算力全栈 |

```bash
# 先干跑预览将要创建的软链，不修改磁盘
./install.sh --profile local --dry-run

# 执行安装（软链到 ~/.gemini/config/{plugins,skills} 与 ~/.local/bin）
./install.sh --profile local
# 或：./install.sh --profile cluster
# 或：./install.sh --profile pai
```

### 方式 2：仅安装指定组件

```bash
./install.sh --only local-toolkit,storage-audit
./install.sh --only aliyun-pai,dsw-watchdog
```

### 卸载与自定义安装路径

```bash
# 仅移除指向本仓库的软链，绝不误删无关文件
./install.sh --uninstall --profile all

# 自定义目标目录
./install.sh --profile local \
  --plugins-dir ~/.gemini/config/plugins \
  --skills-dir ~/.gemini/config/skills \
  --bin-dir ~/.local/bin
```

> [!TIP]
> 请确保 `~/.local/bin` 已加入 `PATH`。默认情况下 `install.sh` 遇到已有且不指向本仓的文件/目录会拒绝覆盖并报错，仅在显式传入 `--force` 时才替换。

---

## 配置与密钥边界

所有真实集群配置、主机清单、SSH 公钥和云端凭据都保存在**本仓库之外**，可基于 [`docs/examples/`](./docs/examples) 中的脱敏模板初始化：

| 组件 | 仓库内模板 | 推荐本机存放路径（仓外） |
| :--- | :--- | :--- |
| `aliyun-pai` | [`skills/aliyun-pai/examples/local-profiles-example.json`](./skills/aliyun-pai/examples/local-profiles-example.json) | `~/.config/aliyun-pai/profiles.json` (`chmod 600`) |
| `dsw-watchdog`（守护端） | [`docs/examples/dsw-watchdog.config.example.json`](./docs/examples/dsw-watchdog.config.example.json) | `/mnt/shared/_dsw_watchdog/config.json`（网关机） |
| `dsw-watchdog`（SSH 同步） | [`docs/examples/dsw-ssh-profile.example.json`](./docs/examples/dsw-ssh-profile.example.json) | `~/.config/codex-orchestrator/dsw_ssh_profile.json` |
| `dsw-watchdog`（`launchd`） | [`docs/examples/dsw-ip-sync.plist.example`](./docs/examples/dsw-ip-sync.plist.example) | `~/Library/LaunchAgents/com.example.dsw-ip-sync.plist` |
| `conversation-organizer` | [`docs/examples/daily-conversation-organizer.sidecar.example.json`](./docs/examples/daily-conversation-organizer.sidecar.example.json) | `~/.gemini/config/sidecars/daily-conversation-organizer/sidecar.json` |
| `codex-ssh-manager` | 通过 CLI 交互生成 | `~/.codex-ssh/hosts.tsv` 与 `~/.ssh/config` |

---

## 验证与测试

每个组件均自带离线标准库单元测试，`tests/test_install.py` 同时包含安装器回归与仓库敏感信息防泄漏检查：

```bash
# 安装器与仓库卫生检查
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v

# 各子模块单元测试
(cd plugins/local-toolkit && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
(cd plugins/storage-audit && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
(cd skills/aliyun-pai && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s scripts -p 'test_*.py' -v)
(cd skills/conversation-organizer && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s scripts -p 'test_*.py' -v)
(cd ops/dsw-watchdog && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
(cd ops/dsw-cpu-keepalive && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
```

---

## 仓库目录结构

```text
codex-orchestrator-extras/
├── README.md                          # 英文总览
├── README_ZH.md                       # 中文总览（本文件）
├── LICENSE                            # MIT 协议
├── install.sh                         # 模块化软链安装器 (--profile / --only / --uninstall)
├── plugins/
│   ├── local-toolkit/                 # ag-peek CLI + local-reader 技能 + AGENTS.md 路由规则
│   └── storage-audit/                 # storage-audit / cpfs-audit CLI + DuckDB SQL + ossfs2 归档器
├── skills/
│   ├── aliyun-pai/                    # pai_ctl.py + pai_dlc_adapter.py (batch_cli Protocol v1)
│   └── conversation-organizer/        # conv_curator.py + 分类规范 + 每日进展复盘工作流
├── ops/
│   ├── codex-ssh-manager/             # Zsh SSH 主机注册与配置管理向导
│   ├── dsw-cpu-keepalive/             # 零设备侵入 Linux CPU 保活守护
│   └── dsw-watchdog/                  # PAI DSW 看门狗 + 固定公钥 SSH/AGENTS.md 动态 IP 同步
├── docs/examples/                     # 脱敏配置、Sidecar 与 launchd 模板
└── tests/
    └── test_install.py                # 安装器一致性测试 + 敏感信息防泄漏检查
```

---

## License

基于 [MIT License](./LICENSE) 开源。
