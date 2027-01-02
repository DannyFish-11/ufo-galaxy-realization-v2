# 安装和使用

## 要准备什么

- **Python 3.10 或更新**，64 位（3.11–3.13 都实际跑过）。Windows 安装时勾上「Add python.exe to PATH」
- **Git**
- 硬盘留 10 GB（依赖约 2–6 GB，本地模型另算）
- 不用自己装：Node.js（没有会自动装一份）、数据库、NATS、Docker
- 想用本地模型就装 [Ollama](https://ollama.com/download)；只用云端 API 可以不装

Windows 直接用，不需要 WSL2。

## 从克隆到能用

```bash
git clone --depth 1 https://github.com/DannyFish-11/ufo-galaxy-realization-v2.git
cd ufo-galaxy-realization-v2
```

| | 启动 | 停止 |
|---|---|---|
| Windows | 双击 `start.bat` | 双击 `stop.bat` |
| Linux / macOS | `./start.sh` | `./stop.sh` |

第一次启动会自己建好虚拟环境（`.venv`），先装启动必需的那几个依赖就起来；其余的依赖和桌面窗口在后台下，
你先用着。下好以后窗口自己打开，其余功能挑你没在用的时候自动接上。中途断了，再启动一次会接着装。
以后启动直接就开。再点一次 `start.bat` 不会起两份，只是把窗口叫出来。

`python main.py` 和 `start.bat` 是同一条路，用哪个都行。

**国内网络**：官方、清华、阿里云三个源会同时问一下，谁快用谁。想固定用哪个，在 `.env` 里写
`GALAXY_PIP_INDEX=地址`。克隆本身很慢的话见 [README](README.md#1-克隆仓库)。

## 填 API Key

三种办法，填一次就行，重启还在：

- 启动后在面板的设置里填（推荐，马上生效）
- `python main.py --setup`，一项一项问
- 写进 `.env`（第一次启动时自动生成），改完重启

一个都不填也能启动：装了 Ollama 就用本地模型。

---

## 🧠 选主脑档位（首次启动会问你）

第一次 `python main.py` 时，终端会按**实际探测到的硬件**推荐一档并列出全部档位：

| 档 | 组成 | 看 / 听 / 说 | 硬件门槛 |
|----|------|-------------|---------|
| **A** | Gemma 4 系（单模型，档内按显存再挑一个） | 原生 / 原生 / TTS 桥 | 无独显也能跑 |
| **B** | MiniCPM-o 4.5（单模型，全模态）；装好并测过速的机器换成 5.5 | 全原生 | 4.5 约 11 GB 显存（**跑起来**的量，不是 6 GB 的权重量）；5.5 见[下面](#minicpm-o-55边听边看边说) |
| **C** | **双模型**：推理位 Qwen3.6-35B-A3B 常驻独显 + 感知位（Gemma 4 系 / MiniCPM-o 四选一，可随时换）用剩下的显存，不够的在内存里跑 | 全原生 | 见下 |

三点值得先知道：

- **档位和云端 API 不是二选一。** 本地两位、云端 API 三者同时存在、同时可用；
  只要其中任意一个在，系统都跑得下来。云端 API 是给特定任务专门用的，不是"兜底"。
- **感知位可以随时换人**，推理位相对常驻 —— 换感知位（换到 Gemma 4 还是 MiniCPM-o）
  不会动独显上那一位。面板「模型」tab 或 `POST /api/v1/models/slot` 都能换。
- **没选过就会问。** 生成的 `.env` 里 `OLLAMA_MODEL` 刻意留空；
  一旦它有值，选档界面就会被跳过（`resolve_main_brain` 的第一条判据就是它）。

### 让 MiniCPM-o 自己听、自己说

Ollama 里的 MiniCPM-o 只能看图和读写文字，它的耳朵和嘴用不上。要用，得另外起一个能收发声音的服务，
程序会自己接上（没起来之前照常用 Whisper 听、TTS 说，起来后自动换过去）：

```bash
# Linux + NVIDIA 显卡（Windows 用 WSL2）
pip install vllm vllm-omni
vllm serve openbmb/MiniCPM-o-4_5 --omni --trust-remote-code --port 32550
```

地址不是 `localhost:32550` 就改 `GALAXY_MINICPM_SERVER_URL`。SGLang-Omni 起的同样能用来听和说；
边听边说的实时对话目前只对接了 vLLM-Omni 的接口。

**先看显存。** 官方给的单卡配置面向大显存卡；24 GB 的卡，光思考那一部分的权重就要约 17.5 GB，
官方是拆到六张卡上跑。8 GB / 12 GB 的卡跑不了这一套 —— 这样的机器用桥接的听和说，或者配云端实时语音。

### MiniCPM-o 5.5：边听边看边说

5.5 是 35B 的混合专家模型，每一刻只用到其中一小部分。把专家放内存、其余放显卡，8 GB 显存 + 64 GB 内存的
机器就有机会跑它的实时对话。能不能跟得上说话的速度，要在那台机器上真测：

```bash
python scripts/setup_omni_talk.py          # 看看还缺什么
python scripts/setup_omni_talk.py --all    # 编引擎、下权重（二十多 GB）、测速；测之前先关掉 Galaxy
```

- 编引擎要 git、CMake、CUDA Toolkit，Windows 上还要 Visual Studio 生成工具（勾「使用 C++ 的桌面开发」）。缺哪个脚本会说。
- **测出来跟得上**，B 档就换成 5.5：听、看、说由它自己来，打字和干活还是走云端 API。没有云端 API 时文字由 4.5 来答，
  这时两个会抢显存，不建议。
- 测速时还会请它「打开记事本，再查一下天气」：它分得清前一件自己做、后一件交出去，以后**打开、点、输入、翻页**这种顺手一下的
  电脑操作就由它自己来，没做成的转给云端；分不清就和以前一样全交给云端。
- **跟不上**就什么都不改。用着用着跟不上，也会自动换回本机拼的那套实时对话（听写 + 模型 + 语音合成）。
- **它能说着话自己把事交出去**：你说「帮我打开记事本」，它答应着就交给智能体去做，做完由它自己的声音告诉你。这样更吃力，
  所以测速先量这一种；跟不上、或者它不会交，才量只听、看、说的那种。结果记下来，平时就按那种开，没有开关要选。
- 只听、看、说的那种，要不要做事由智能体在旁边听着判断；做完由本机的语音合成来念，和它自己的声音不一样。
- 它一次只开一场。电脑上正聊着，手机打进来的通话用本机拼的那套。

### C 档：把推理位真正架起来

推理位登记的驻留量是 7.3 GB，而权重有 18 GB —— 这个差额**完全来自专家卸载**
（MoE 每 token 只激活约 3B，把专家 FFN 留在内存、注意力留显存）。而 PyPI 上的
`llama-cpp-python`（实测至 0.3.34）既不透出 `n_cpu_moe` 也不透出 `override_tensor`，
**进程内这条路做不到这次卸载**。所以推理位走 llama.cpp 的 server：

```bash
# 体检：算出 --n-cpu-moe 的层数、检查权重和二进制在不在，并给出完整命令
python scripts/setup_reasoning_slot.py

# 顺带把权重下下来（约 18 GB）、把三个环境变量写进 .env
python scripts/setup_reasoning_slot.py --download --write-env

# 直接把 llama-server 拉起来（前台运行）
python scripts/setup_reasoning_slot.py --start
```

`llama-server` 二进制需要**你自己装**（脚本不会替你下载并执行二进制）：

```bash
git clone https://github.com/ggml-org/llama.cpp && cd llama.cpp
cmake -B build -DGGML_CUDA=ON && cmake --build build -j --target llama-server
```

装在非标准位置就用 `GALAXY_LLAMA_SERVER_BIN=/绝对/路径` 指过来。接进路由的三个键：

```bash
GALAXY_LOCAL_OPENAI_URL=http://127.0.0.1:18080/v1
GALAXY_LOCAL_OPENAI_MODEL=qwen3.6:35b-a3b
GALAXY_LOCAL_OPENAI_SERVES=qwen3.6:35b-a3b   # 声明这个 server 伺候的是哪一位
```

若你的 server 按自己那套命名报模型 id（不是目录里的 tag），把 `_SERVES` 设成目录
tag 即可 —— 路由靠它把请求投准槽位。

> **少跑一个模型会明说。** 某一位的加载后端没装、或者装了也做不到目录声称的落位时，
> 每次启动的终端上都会打出具体是哪一位、缺什么、怎么装；面板的 `/api/v1/models/tier`
> 与 `/slot` 响应里也带同一份 `runtime_gaps`。不会出现"以为两个都在跑、其实只有一个"。

---

## 看看对不对

```bash
python main.py --check-only    # 每个模块查一遍，不启动
python main.py doctor          # 给启动器自己做体检
```

- 接口文档：http://localhost:9000/docs
- 健康检查：http://localhost:9000/health
- 日志：`logs/lumiv.log`；装依赖的过程：`logs/install.log`

别的程序要调接口，得带上令牌（第一次启动时生成，在 `data/api_token.json`；自己在 `.env` 里写了
`GALAXY_API_TOKEN` 就是那个）：

```bash
curl -X POST http://localhost:9000/api/v1/chat \
  -H "Authorization: Bearer 你的令牌" -H "Content-Type: application/json" \
  -d '{"message": "你好"}'
```

## 更新

```bash
git pull
```

然后照常启动。在跑的那份是旧代码，会自动换成新的；新版本多了依赖也会自己补上。

## 遇到问题

**提示没找到 Python**：从 https://www.python.org/downloads/ 装 64 位的，勾上「Add python.exe to PATH」，重新打开窗口。

**有依赖没装上**：屏幕上会说是哪几个，原因在 `logs/install.log`。用不着它们也能启动；想再试一次用 `python main.py install`。

**环境弄乱了，想重来**：停掉，删掉 `.venv` 文件夹，再启动。数据和设置在 `data/` 和 `.env` 里，不受影响。

**端口 9000 被别的程序占着**：屏幕上会说是谁。关掉它，或者换个端口：`python main.py --port 9010`。

**桌面窗口没出来**：看 `logs/electron.log`。窗口的组件没下完时，再启动一次会接着下。

**开机就启动**：`python main.py --autostart`；取消用 `--autostart-remove`。

## 数据库、NATS

都不用装。默认用文件存储，NATS 由程序自己带起来；起不来时消息改走进程内部，单机不受影响。

已经有 PostgreSQL / Redis / Qdrant 想接上，就在 `.env` 里写地址：

```bash
DATABASE_URL=postgresql://用户:密码@localhost:5432/数据库
REDIS_URL=redis://localhost:6379
QDRANT_URL=http://localhost:6333
```

## 服务器上跑

没有屏幕的机器用 `python main.py --backend`（不开窗口）。用容器见 [deploy/README.md](deploy/README.md)。

## 更多

- 架构：`docs/UNIFIED_SUBJECT_ARCHITECTURE.md`
- 现状（哪些实测过、哪些没有）：`docs/SYSTEM_STATUS.md`
- 所有命令：`python main.py --help`
