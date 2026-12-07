# AppTest — 内部 Android 真机自动化测试平台

> 当前进度：**阶段 0-1 已完成**（单机自动化闭环可运行），**阶段 2 已接入**
> （自然语言规划 + VL 元素识别候选库 + 失败自愈 + 录屏/日志产物），阶段 3-7 扩展点已预留。

一个面向公司内部的 APP 自动化测试平台：

- **内置图标库**：把 App 的按钮/图标截图放进 `elements/<app>/`，即完成元素注册
- **CV 识别**：OpenCV 模板匹配（支持阈值、灰度、多尺度、失败调试图）
- **YAML 用例**：用自然结构描述「先点啥 → 点了之后输入什么 → 断言什么」
- **队列执行**：执行引擎逐步下发动作到真机（Airtest/adb）
- **产物齐全**：每步截图、CV 命中分数、JSON 结果、单文件 HTML 报告

## 目录结构

```
apptest/
├── apptest/                 # 包源码（按功能组织）
│   ├── core/                # 配置(.env 校验) / 类型化错误 / 结构化 JSON 日志
│   ├── driver/              # 设备抽象：Airtest 真机驱动 + Mock 驱动 + adb 发现
│   ├── vision/              # 元素注册表(图标库) + CV 模板匹配
│   ├── runner/              # YAML 用例 DSL + 执行引擎
│   ├── report/              # HTML 报告渲染（单文件自包含）
│   └── cli/                 # 命令行入口
├── elements/                # ★ 内置图标库（按 app 分目录）
│   └── demo/                #   _meta.yaml + 8 个示例图标
├── demos/cases/             # 示例用例（login.yaml / navigation.yaml）
├── scripts/gen_demo_icons.py
├── runs/                    # 运行产物：<run_id>/{shots,result.json,report.html}
├── .env.example             # 全部配置项说明
└── pyproject.toml
```

## 快速开始

```bash
# 1. 安装（或直接 PYTHONPATH=<项目根> 运行）
pip install -e .

# 2. 检查设备
apptest devices

# 3. 跑示例（无真机时先体验全链路）
APPTEST_MOCK_DRIVER=true python3 -m apptest run demos/cases/login.yaml

# 4. 跑你的真机
python3 -m apptest run demos/cases/login.yaml --serial <设备号> \
  -P username=real_user -P password=real_pass
```

## 如何接入你的 App（3 步）

1. **截图入元素库**：真机上截取按钮/图标（建议 60~300px，可带少量留白），
   放入 `elements/<你的app>/`，文件名即元素名，如 `cart_btn.png`。
   需要调阈值/点击偏移时，在同目录 `_meta.yaml` 里声明（全部可选）。
2. **写用例**：复制 `demos/cases/login.yaml`，改 `package` 和 steps。
3. **执行**：`python3 -m apptest run <用例>.yaml`，到 `runs/<run_id>/report.html` 看报告。

## 用例 DSL 速查

```yaml
name: 用例名
app: demo                    # 对应 elements/ 下的目录
package: com.example.demo    # 被测 App 包名
params: { username: demo }   # 模板变量，--param 可覆盖，敏感值走环境/参数注入
fail_fast: true              # 失败即停；false = 软失败继续跑

steps:
  - { action: launch_app }
  - { action: wait_element,  element: login_btn, timeout: 15 }
  - { action: input,         element: username_icon, text: "{{username}}" }
  - { action: tap,           element: login_btn }        # 或 x/y 坐标
  - { action: swipe,         direction: up }
  - { action: long_tap,      element: card, duration: 1.5 }
  - { action: keyevent,      key: back }
  - { action: assert_exists, element: home_avatar, message: 应进入首页 }
  - { action: assert_not_exists, element: error_dialog }
  - { action: sleep, seconds: 2 }
  - { action: screenshot }
  - { action: install_app, apk: /path/to/app.apk }
  - { action: stop_app }
```

## 阶段 2：一句话跑用例（AI Agent）

```bash
# 1. 起本地模型（vLLM，OpenAI 兼容接口），详见下节「本地模型部署」
#    也可换成任意云端 OpenAI 兼容接口，只改 .env 三个变量即可

# 2. 只做规划，先看模型生成的用例草稿（不碰设备动作）
python -m apptest ai "打开 PetSpace 发一条动态，标题和正文都写加油" --app petspace --dry-run

# 3. 直接执行：拍照识别元素 → 规划 → 执行 → 失败时视觉自愈
python -m apptest ai "打开 PetSpace 发一条动态，标题和正文都写加油" \
  --app petspace --serial 10ADB61ASQ0019K --save-case

# 4. 单独识别当前页面可点元素，产出候选库 + 审核页
python -m apptest elements detect --app petspace --page home --hint "只看底部 Tab 与右上角"

# 5. 人工审核后入库（同时合并 _meta.yaml）
python -m apptest elements review --app petspace
python -m apptest elements approve --app petspace            # 全部
python -m apptest elements approve --app petspace --names publish_btn,home_plus
```

### 本地模型部署（vLLM + Qwen3-VL）

规划与视觉识别都走 OpenAI 兼容协议，因此本地起一个 vLLM 即可，数据不出网：

```bash
# GPU 机器上（需 NVIDIA 驱动 + nvidia-container-toolkit）
docker run -d --name vllm-qwen3-vl --gpus all -p 8008:8008 \
  -v /home/<user>/.cache/huggingface:/root/.cache/huggingface \
  -e HF_HUB_OFFLINE=1 -e HF_HOME=/root/.cache/huggingface \
  vllm/vllm-openai:latest \
  --model Qwen/Qwen3-VL-4B-Instruct \
  --host 0.0.0.0 --port 8008 \
  --limit-mm-per-prompt '{"image":5}' \
  --trust-remote-code
```

对应 `.env`：

```ini
APPTEST_LLM_BASE_URL=http://<模型机器IP>:8008/v1
APPTEST_LLM_API_KEY=local-vllm          # vLLM 不校验，填任意非空值
APPTEST_LLM_MODEL=Qwen/Qwen3-VL-4B-Instruct
APPTEST_LLM_VISION_MODEL=Qwen/Qwen3-VL-4B-Instruct
APPTEST_LLM_TIMEOUT=180                 # 本地 4B 模型首包较慢，别用默认 90
```

自检：

```bash
curl http://<模型机器IP>:8008/v1/models        # 应返回模型名
python -m apptest ai "打开 PetSpace 发一条动态" --app petspace --dry-run
```

注意：
- `APPTEST_LLM_MODEL` 必须与 vLLM 启动时的 `--model` **完全一致**（含大小写与斜杠）。
- `APPTEST_LLM_VISION_MODEL` 留空会复用 `APPTEST_LLM_MODEL`；Qwen3-VL 两者同源，可直接复用。
- 服务不在本机时不能用 `127.0.0.1`；`--host 0.0.0.0` 只是绑定容器内网卡，还需 `-p` 端口映射和防火墙放行。
- `--limit-mm-per-prompt '{"image":5}'` 决定单次请求可带几张图，低于平台一次送图数量会导致请求被拒。

每次运行产物（`runs/<run_id>/`）：

| 产物 | 说明 |
|---|---|
| `shots/` | 每步截图（含 AI 首屏识别图、自愈现场图） |
| `video.mp4` | 真机录屏（`adb screenrecord`，可在报告里直接回放） |
| `run.log` / `run.jsonl` | 本次运行的人类可读日志 / 结构化 JSONL |
| `plan.yaml` | 自然语言生成的用例（可直接人工修改后 `apptest run`） |
| `result.json` / `report.html` | 结构化结果 / 单文件报告（含产物清单） |

候选元素落 `elements_candidates/<app>/<session>/`：`crops/` 裁剪图、`index.json`、
`overlay.png` 框选预览、`review.html` 审核页。**故意不直接写入 `elements/`**，
避免模型误判污染图标库；审核通过才由 `elements approve` 并入。

## 配置

全部走环境变量 / `.env`（见 `.env.example`），启动时集中校验、快速失败。
常用：`APPTEST_MATCH_THRESHOLD`（匹配阈值，默认 0.80）、`APPTEST_MULTI_SCALE`
（多设备分辨率差异大时开 `true` + `APPTEST_MATCH_SCALES=0.9,1.0,1.1`）、
`APPTEST_MOCK_DRIVER`（无真机联调）。

模型相关（`apptest/core/config.py` → `LLMSettings`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `APPTEST_LLM_BASE_URL` | 空 | OpenAI 兼容地址，**要带 `/v1`**，客户端自动拼 `/chat/completions` |
| `APPTEST_LLM_API_KEY` | 空 | 云端填真实 key；本地 vLLM 填任意非空值 |
| `APPTEST_LLM_MODEL` | 空 | 文本模型名，必须与服务端 `--model` 一致 |
| `APPTEST_LLM_VISION_MODEL` | 空 | 视觉模型名，留空回退 `APPTEST_LLM_MODEL` |
| `APPTEST_LLM_TIMEOUT` | 90 | 单次请求超时（秒），本地小显卡建议 180 |
| `APPTEST_LLM_MAX_TOKENS` / `APPTEST_LLM_TEMPERATURE` | 2048 / 0.2 | 生成上限 / 采样温度 |

`BASE_URL`、`API_KEY`、`MODEL` 三项缺任一，`LLMClient` 构造时即抛
`LLMNotConfiguredError` 并提示缺哪个变量（CI 里可据此跳过 AI 用例）。

**`.env` 加载规则**（`apptest/cli/main.py::_load_dotenv`）：

- 只从**当前工作目录**读 `.env`、`.env.local`，因此要在项目根（`apptest/`）下执行
  `python -m apptest ...`，否则配置不生效。
- 用 `os.environ.setdefault` 注入：**已存在的系统环境变量优先**，`.env` 不会覆盖它，
  临时改配置可 `export APPTEST_LLM_MODEL=xxx` 或 PowerShell `$env:APPTEST_LLM_MODEL="xxx"`。
- `--env-file <路径>` 参数**当前未生效**（仅声明），不要依赖它切配置文件。

## 路线图（已预留扩展点）

| 阶段 | 内容 | 现状 |
|---|---|---|
| 0-1 | 环境 + 单机自动化（本仓库） | ✅ 已完成 |
| 2 | AI Agent 闭环：自然语言 → VL 看图 → 动作 | ✅ 已接入：`agent/`（规划器 + 识别器 + 自愈）、`vision/candidates.py`（候选库审核）、录屏/日志产物 |
| 3 | 任务调度 + 设备管理 | 预留：`Runner` 无状态、可被调度器并发实例化；`DeviceInfo.status` 已建模 |
| 4 | 文件存储 / 日志 / 录屏 / 崩溃采集 | 预留：JSONL 日志已带 run_id；runs 目录结构即对象存储映射 |
| 5 | Web 后台 | 预留：`pyproject.toml [web]` extra；`ElementRegistry.register_image` 即上传接口内核 |
| 6 | 报告渲染 / Jira·禅道回调 / CI | 预留：`RunResult.to_dict()` 为标准 payload |
| 7 | 扩容真机 / 稳定性 | — |

### 阶段 2 的 VL 方案（已选定：本地 vLLM + Qwen3-VL-4B）

| 方案 | 优点 | 缺点 | 现状 |
|---|---|---|---|
| 本地 vLLM + Qwen3-VL-4B（**当前**） | 数据不出网、零调用成本 | 需 GPU（4B 约 8~10GB 显存）、冷启动慢 | ✅ 默认方案，部署见上文 |
| 云端 VL API（GPT-4o / Qwen-VL） | 效果更好、零运维 | 数据出网、按量计费、限流 | 可选：只改 `.env` 三个变量即可切换 |
| 纯 CV | 免费、快、稳 | 依赖图标截图、UI 改版需维护 | 保留为默认主路径 |

架构不变：**CV 模板匹配为主，VL 兜底**——图标库命中直接执行（毫秒级、零成本）；
未命中时把截图发给 VL 模型，返回「元素描述 → 坐标/动作」，并把结果回写图标库（自愈）。

Qwen3-VL-4B 的取舍（实测导向）：
- 4B 能稳定识别「按钮/输入框/底部 Tab」这类结构，复杂语义（图标含义、弹窗文案判断）
  明显弱于云端大模型，识别结果建议**走 `elements review` 人工确认**再入库。
- `--limit-mm-per-prompt '{"image":5}'` 够平台单步送图；整屏识别一次只送 1 张，无需调大。
- 单请求首包比云端慢，`APPTEST_LLM_TIMEOUT` 保持 180，别用默认 90。

---

## macOS 运行说明

代码本身跨平台（无 Windows 专有 API、无硬编码路径，临时目录走 `tempfile`），
macOS（Intel / Apple Silicon）可完整跑通阶段 0-1。以下是 macOS 特有的 4 个坑。

### 1. 安装 adb（必须）

```bash
brew install --cask android-platform-tools
adb version          # 验证
```

若 `apptest devices` 报「未找到 adb」，用绝对路径指定：

```bash
export APPTEST_ADB_PATH=$(which adb)
# Apple Silicon 通常是 /opt/homebrew/bin/adb，Intel 是 /usr/local/bin/adb
```

### 2. Python 与 Airtest 安装

```bash
# 建议用 uv 或 venv，避免污染系统 Python
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

# Apple Silicon + 新版 numpy/opencv 冲突时（Airtest 会拉 numpy<2）：
pip install "numpy<2" "opencv-python<4.10" --force-reinstall
```

### 3. 连接手机（macOS 无驱动但要注意授权）

```bash
adb devices     # 首次连接手机上要点「允许 USB 调试」
```

若显示 `unauthorized`：拔插数据线 → 手机「开发者选项」里撤销 USB 调试授权 → 重新授权。
若显示 `no permissions`（部分机型/Linux 虚拟机）：

```bash
adb kill-server && adb start-server
```

### 4. 屏幕截图权限（Airtest 录屏相关）

阶段 0-1 的截图走 `adb exec-out screencap`，**不需要** mac 系统截屏权限。
但阶段 4 接录屏（`adb shell screenrecord`）也走 adb，同样不受影响。
只有将来接 iOS / 或用 Airtest IDE 的桌面窗口模式时才需要在
「系统设置 → 隐私与安全性 → 屏幕录制」里授权。

### 一条命令验证

```bash
APPTEST_MOCK_DRIVER=true python3 -m apptest run demos/cases/login.yaml
# 期望末行：[PASSED ] 登录冒烟测试
```

---

## 架构说明：为什么动作走 adb 而不是 Airtest

早期版本用 Airtest 的 `Android` 类做设备连接，在 Windows 上会遇到：

```
adb -s Android:///10ADB61ASQ0019K get-state
error: unknown host service
```

原因是 Airtest 内部自建 adb 客户端（用自己的 adb 路径与 server 参数），
传入 URI 格式不当或 adb 版本不一致时会直接失败，且报错信息难以定位。

**现在的分层**：

| 能力 | 实现 | 说明 |
|---|---|---|
| 连接/截图/点击/滑动/按键/装包/启停 | **adb 原生**（`exec-out screencap`、`shell input`） | 报错即 adb 原文，跨平台一致 |
| 中文/emoji 输入 | **Airtest Yosemite 输入法**（`ADB_INPUT_TEXT` 广播），降级 **ADBKeyboard**，再降级明确报错 | 仅非 ASCII 文本才走此路径 |
| 图像识别 | 自研 OpenCV 模板匹配 | 不受 Airtest 版本影响 |

### 中文输入的前置条件

Yosemite 输入法需要设备上安装 `Yosemite.apk`（AirtestIDE 连接设备时会自动安装）。
首次使用建议：**先用 AirtestIDE 连一次手机**，再回到本平台跑用例，中文输入即可生效。
若不想用 AirtestIDE，可安装 ADBKeyboard：

```bash
adb install ADBKeyboard.apk
adb shell ime enable com.android.adbkeyboard/.AdbIME
```

### 常见 adb 报错

| 报错 | 原因 | 处理 |
|---|---|---|
| `unknown host service` | 多个 adb 版本争抢 5037 端口 | `adb kill-server && adb start-server`，并统一 `APPTEST_ADB_PATH` |
| `unauthorized` | 手机未授权调试 | 手机上点「允许 USB 调试」 |
| `device offline` | 连接不稳定 | 换数据线/换 USB 口，`adb reconnect` |
