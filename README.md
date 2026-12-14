# 渡口 · ferry

规则驱动的本地端口转发器。一条「转发规则」= 监听端口 → 上游地址 + 可选处理器（图片压缩 / 密钥鉴权），同时支持 HTTP 与纯 TCP。

一个进程内跑所有规则、控制台和托盘图标；进程退出，端口全部释放，不会留下孤儿进程。

## 下载（免安装）

不装 Python 也能用：到 [Releases](https://github.com/Zhen2328/ferry/releases) 下载 `ferry-0.2.3-win64.zip`，解压后双击 `ferry.exe`。

- 包内是 PyInstaller onedir 产物，整个 `ferry` 目录拷到任意位置即可运行
- 首次启动是空白配置（0 条规则、不开机自启），在控制台「新建规则」开始
- 控制台只绑 `127.0.0.1:18210`；托盘图标颜色表示整体状态

## 功能

- **多规则**：任意条 HTTP / TCP 规则，端口、上游、启停各自独立
- **图片压缩**：按视觉 token 上限缩放请求体里的图片（默认 1024 token），只对命中白名单路径的请求生效，其余原样透传
- **每规则密钥**：可单独开关，支持 `Authorization: Bearer`、`x-api-key`、`?api_key=`
- **控制台**：`http://127.0.0.1:18210/` 规则列表、状态灯、实时计数、编辑校验、密钥生成、设置
- **控制台复用**：页面开着时，重复双击 exe / 点托盘「打开控制台」会让已打开的页面闪一下（标题来回跳、左上角高亮）并**把窗口提到最前**（最小化也会还原），不再叠新标签；没开或找不到窗口时，开一个独立控制台窗口（Edge/Chrome `--app` 模式，无标签栏，标题固定是「渡口 · 控制台」）
- **托盘图标**：颜色表示整体状态，右键可直接启停单条规则、开关开机自启、退出
- **热生效**：改 `rules.json` 或控制台保存后立即生效，只改上限/密钥不会重启规则
- **硬校验**：端口冲突、端口越界、cap 非 32 倍数、密钥为空/重复等直接拒绝保存并给出原因
- **便携**：PyInstaller onedir 打包，整个目录拷走即可运行；控制台只绑本机

## 环境

- Windows 10 / 11 x64（托盘依赖 pystray 的 Win32 后端）
- Python 3.10+（运行源码时）
- 依赖：`Pillow`、`pystray`

## 快速开始（源码）

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

copy rules.example.json rules.json
:: 编辑 rules.json：改端口、上游、密钥

python run.py
```

启动后默认打开控制台 `http://127.0.0.1:18210/`。开机自启带 `--silent`，不弹浏览器。

常用参数：

```bat
python -m ferry --check                 :: 只校验配置
python -m ferry --config other.json     :: 指定配置文件
python -m ferry --no-tray               :: 纯后台，无托盘
python -m ferry --silent                :: 启动后不自动打开控制台
python -m ferry.selftest                :: 规则模型 / 硬校验自测
```

## 常见用法

现成的配置在 [`examples/`](examples/)，可以直接当 `rules.json` 用，也可以拿单条规则贴进自己的 `rules.json`：

```bat
ferry.exe --config examples\lan-llm.json
```

### 1. 手机 / 平板用本机的 LLM —— `examples/lan-llm.json`

规则绑 `0.0.0.0:18201` → `127.0.0.1:18200`，开密钥、开图片压缩。客户端（Chatbox、Cherry Studio 等）Base URL 填 `http://<电脑IP>:18201/v1`，密钥填 `auth.keys` 里那串。

防火墙要放行（管理员权限的 cmd，一次即可）：

```bat
netsh advfirewall firewall add rule name="ferry 18201" dir=in action=allow protocol=TCP localport=18201
```

看本机 IP：`ipconfig`。手机和电脑要在同一个 Wi-Fi / 网段。

### 2. 局域网共享本机服务 —— `examples/lan-web.json`

绑 `0.0.0.0` 就能被同网段访问。开着鉴权时客户端任选一种带法：

```
Authorization: Bearer <密钥>
x-api-key: <密钥>
?api_key=<密钥>
```

把 `auth.on` 改成 `false` 就完全不设防 —— 同网段任何人都能进，别在公共网络上这么干。

### 3. 转发内网机器（SSH / MySQL / 远程桌面）—— `examples/tcp-internal.json`

纯 TCP 管道，`upstream` 写 `主机:端口`（不要带 `http://`）。绑 `127.0.0.1` 就只有本机能用：

```bat
ssh -p 18222 用户名@127.0.0.1
```

想让同网段也能用就把 `listen` 改 `0.0.0.0` 并放行对应端口。这条管道不加密，安全性由上游协议自己负责（SSH/HTTPS 没问题，裸 MySQL 建议只绑本机）。

### 4. 只压图，其余原样透传

`image.mode` 用 `auto`：只有命中 `image.paths` 白名单、`Content-Type: application/json`、而且请求里真的有图片时才处理，其他请求（含流式 SSE）字节级原样转发。同一个端口不需要第二条规则。

### 5. 改密钥 / 临时关掉某条

控制台改完保存即时生效，只改 `cap` 或密钥不会重启规则、正在跑的连接不断。临时不用某条规则，在托盘右键菜单或控制台点一下启停即可，不用删配置。

### 6. 几个常见的坑

- 控制台端口（默认 `18210`）同时是单实例锁，**不能和任何规则端口重复**
- `image.cap` 必须是 32 的倍数（32×32 像素 = 1 token），且 ≥ 32
- `auth.on = true` 但 `keys` 为空，保存会被直接拒绝
- TCP 规则的上游写成 `http://host:port` 会被拒绝
- 同一进程里两条规则不能抢同一个端口

## 配置

完整示例见 [`rules.example.json`](rules.example.json)。最小规则：

```json
{
  "version": 1,
  "manager": { "console": { "listen": "127.0.0.1", "port": 18210 } },
  "rules": [
    {
      "id": "llm-main",
      "name": "本地 LLM",
      "type": "http",
      "enabled": true,
      "listen": "0.0.0.0",
      "port": 18201,
      "upstream": "http://127.0.0.1:18200",
      "image": { "on": true, "mode": "auto", "cap": 1024, "quality": 92,
                 "paths": ["/v1/chat/completions"] },
      "auth": { "on": true, "keys": ["PASTE-YOUR-KEY-HERE"] }
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `type` | `http`（可挂图片/密钥）或 `tcp`（纯管道，转 SSH/数据库等） |
| `listen` / `port` | 监听地址与端口；`0.0.0.0` 表示局域网可见 |
| `upstream` | http 规则写完整 URL；tcp 规则写 `主机:端口` |
| `image.cap` | 图片压到的视觉 token 上限，必须是 32 的倍数 |
| `image.mode` | `auto`（路径 + JSON + 真有图片才处理）/ `always` / `off` |
| `image.paths` | 只有这些路径才尝试处理，支持 `*` 通配 |
| `auth.keys` | 该规则允许的密钥列表，留空且 `auth.on=true` 会被拒绝保存 |
| `enabled` | 单条启停，不用删配置 |

控制台端口（默认 18210）同时充当单实例锁：第二次启动会检测到已有实例，同路径则打开控制台，不同路径会弹提示框并退出。

## 安全

- 控制台只监听 `127.0.0.1`，并校验随机 token（`X-Console`），外部网页无法驱动
- 规则密钥只存在本地 `rules.json`，本仓库不含任何真实密钥
- `rules.json`、`logs/` 已加入 `.gitignore`，不要提交

## 打包

```bat
pip install pyinstaller
build.cmd
```

产物在 `dist\ferry\`（整个目录一起拷走）。`build.cmd` 会先用 `tools\make-icon.py` 生成图标，避免在仓库里存二进制。

## 目录

```
ferry/            核心包（规则、代理、TCP、图片、控制台、托盘）
console.html      控制台页面（外置，改样式不用重新打包）
run.py            PyInstaller 入口
rules.example.json
examples/         常见用法配置（局域网 LLM、共享服务、内网 TCP）
tools/make-icon.py
build.cmd
```

## 版本

当前 `0.2.4`。

## 许可

[Apache License 2.0](LICENSE)。商用、修改、再分发都可以，保留版权与许可声明即可。
