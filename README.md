# 渡口 · ferry

规则驱动的本地端口转发器。一条「转发规则」= 监听端口 → 上游地址 + 可选处理器（图片压缩 / 密钥鉴权 / HTTPS 证书终端），同时支持 HTTP 与纯 TCP。

一个进程内跑所有规则、控制台和托盘图标；进程退出，端口全部释放，不会留下孤儿进程。

## 下载（免安装）

不装 Python 也能用：到 [Releases](https://github.com/Zhen2328/ferry/releases) 下载 `ferry-0.2.6-win64.zip`，解压后双击 `ferry.exe`。

- 包内是 PyInstaller onedir 产物，整个 `ferry` 目录拷到任意位置即可运行
- 包内 `rules.json` 是示例配置（3 条示例规则，只有「本地 LLM」默认启用，密钥为占位符 `PASTE-YOUR-KEY-HERE` 记得替换；另两条默认停用），可在控制台直接改，或删掉规则从零新建
- 控制台只绑 `127.0.0.1:18210`；托盘图标颜色表示整体状态

## 功能

- **多规则**：任意条 HTTP / TCP 规则，端口、上游、启停各自独立
- **图片压缩**：按视觉 token 上限缩放请求体里的图片（默认 1024 token），只对命中白名单路径的请求生效，其余原样透传
- **每规则密钥**：可单独开关，支持 `Authorization: Bearer`、`x-api-key`、`?api_key=`
- **每规则 HTTPS**：给 http 规则配 `tls`（cert/key）即可让该端口直接提供 HTTPS（TLS 1.2+），证书文件更新（续期）后新连接自动用新证书，不用重启；控制台里也能开关和填路径
- **控制台**：`http://127.0.0.1:18210/` 规则列表、状态灯、实时计数、编辑校验、密钥生成、设置；编辑弹窗按「转发 / 图片处理 / API 密钥 / HTTPS / 备注」分区，当前不生效的选项灰显禁用并标「未生效」，保存校验失败会在对应板块标红并自动定位到出错位置；关闭开关会保留已填的密钥与证书路径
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

### 4. 给端口加 HTTPS —— `examples/https-llm.json`

http 规则加 `tls` 就让**同一个监听端口**直接变成 HTTPS（该端口只认 HTTPS，客户端要改用 `https://`；防火墙端口不用变）。控制台「编辑规则」里也有对应的 HTTPS 开关和证书/私钥路径；关闭开关只会让端口改回 HTTP，已填的路径会保留，下次开启不用重填。

```json
"tls": {
  "on": true,
  "cert": "C:\\certs\\certificates\\zhengli-llm.duckdns.org.crt",
  "key": "C:\\certs\\certificates\\zhengli-llm.duckdns.org.key"
}
```

- `cert` 用含中间证书的 fullchain（lego 生成的 `.crt` 就是），`key` 是私钥；`on` 省略时只要填了 cert/key 也视为开启
- `cert`/`key` 路径写法：相对路径按 **`rules.json` 所在目录**解析（打包版默认就是这个 `rules.json` 所在目录，即 `ferry.exe` 同级；整个安装目录搬走不用改），也支持绝对路径和 `%ENV%` 环境变量；ferry 不会自动搜索证书目录，证书与私钥必须成对填写
- 保存时校验文件存在且能加载；证书已过期或 14 天内过期会给警告（不拦保存）
- 续期后文件一变，新连接自动用新证书（比较 mtime/size），旧连接不受影响；文件短暂缺失时沿用旧证书

**内网服务怎么拿可信证书**：用免费 DuckDNS 子域名 + Let's Encrypt 的 DNS-01 验证，全程不用把端口暴露到公网。

1. 在 https://www.duckdns.org 用 GitHub 登录，建子域名（如 `zhengli-llm`），把它的 current ip 手动改成**电脑的局域网 IP**（如 `192.168.3.71`），记下页面上的 token。`nslookup zhengli-llm.duckdns.org` 应返回该内网 IP。
2. 下载 [lego](https://github.com/go-acme/lego/releases) 的 Windows amd64 单文件 exe（如 `C:\tools\lego\lego.exe`，示例按 v5.10.3），用 DuckDNS 的 TXT 记录向 Let's Encrypt 申请证书（证书 90 天有效）：

```bat
set DUCKDNS_TOKEN=你的token
C:\tools\lego\lego.exe run --accept-tos --email 你的邮箱 --dns duckdns --dns.resolvers 223.5.5.5:53 --domains zhengli-llm.duckdns.org --path C:\certs
```

   证书和私钥会写到 `C:\certs\certificates\zhengli-llm.duckdns.org.crt` 和 `.key`（先练手可加 `--server https://acme-staging-v02.api.letsencrypt.org/directory`，成功后再去掉；注意 staging 留下的同名文件会让正式 `run` 误以为“未到期”，正式签发前把 `certificates\` 里那几个文件删掉，或加 `--renew-force`）。lego v5 把“签发”和“续期”合并成了一个 `run` 子命令——证书还没到期时它会自动跳过、不会重复申请，所以续期也是同一条命令。
3. 自动续期：把同样的命令写进一个 `renew-cert.cmd`（可放在 `certs\` 下，用 `%~dp0` 定位自己，不依赖启动时的工作目录），由 Windows 任务计划每 7 天跑一次（如每天或每周）：

```bat
C:\tools\lego\lego.exe run --accept-tos --email 你的邮箱 --dns duckdns --dns.resolvers 223.5.5.5:53 --domains zhengli-llm.duckdns.org --path C:\certs
```

   lego 默认在证书剩余约 1/3 有效期（约 30 天）时才真正续期，其余时候直接跳过；`--dns.resolvers` 指定 IPv4 递归 DNS，避免在没开 IPv6 的机器上 lego 用 Cloudflare 的 IPv6 DNS 做 TXT 传播检查而超时。想强制重签加 `--renew-force`。

4. 规则里填好 `tls` 后保存，客户端（dsh-go、Chatbox 等）地址改成 `https://zhengli-llm.duckdns.org:18201/v1`。证书只认域名，用 `https://电脑IP:18201` 会报证书不匹配。域名解析到内网 IP，所以只有同一局域网 / 组网内能访问；若域名打不开而 `nslookup` 正常，检查路由器是否开了「DNS 重绑定保护」。

常见坑：路由器不要做 18201 的端口映射（本方案不需要公网入站）；DuckDNS 的 IP 别留成宽带公网 IP；域名换了或电脑局域网 IP 变了，记得改 DuckDNS 并重新 `run` 一次（`--path` 相同会覆盖旧证书）；以后要接星空组网（如 `192.168.188.2`），再建一个子域名指过去，`--domains` 写两个域名签在同一张证书里即可。

### 5. 只压图，其余原样透传

`image.mode` 用 `auto`：只有命中 `image.paths` 白名单、`Content-Type: application/json`、而且请求里真的有图片时才处理，其他请求（含流式 SSE）字节级原样转发。同一个端口不需要第二条规则。

### 6. 改密钥 / 临时关掉某条

控制台改完保存即时生效，只改 `cap` 或密钥不会重启规则、正在跑的连接不断。临时不用某条规则，在托盘右键菜单或控制台点一下启停即可，不用删配置。

### 7. 几个常见的坑

- 控制台端口（默认 `18210`）同时是单实例锁，**不能和任何规则端口重复**
- `image.cap` 必须是 32 的倍数（32×32 像素 = 1 token），且 ≥ 32
- `auth.on = true` 但 `keys` 为空，保存会被直接拒绝
- TCP 规则的上游写成 `http://host:port` 会被拒绝
- 同一进程里两条规则不能抢同一个端口
- `tls` 只支持 http 规则；开 HTTPS 后该端口不再接受明文 HTTP，原来的 `http://` 客户端要改成 `https://`（想两者都要就再开一条 http 规则换端口）
- 证书/私钥填错、文件不存在或无法加载会被拒绝保存并指出原因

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
| `tls.on` | 是否在该监听端口终结 TLS（HTTPS）；省略时填了 cert/key 即视为开启 |
| `tls.cert` / `tls.key` | 证书（含中间证书的 PEM）与私钥（PEM）路径；相对路径按 `rules.json` 所在目录解析，支持绝对路径与 `%ENV%`，不会自动搜索 |
| `enabled` | 单条启停，不用删配置 |

控制台端口（默认 18210）同时充当单实例锁：第二次启动会检测到已有实例，同路径则打开控制台，不同路径会弹提示框并退出。

## 安全

- 控制台只监听 `127.0.0.1`，并校验随机 token（`X-Console`），外部网页无法驱动
- 开启 HTTPS 后，直连端口的流量全程加密；规则密钥不会在局域网中以明文传输（仍建议配合 `auth.on=true`）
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
examples/         常见用法配置（局域网 LLM、共享服务、内网 TCP、HTTPS LLM）
tools/make-icon.py
build.cmd
```

## 版本

当前 `0.2.6`。

## 许可

[Apache License 2.0](LICENSE)。商用、修改、再分发都可以，保留版权与许可声明即可。
