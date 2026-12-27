# Hiro × Yuki：Apple Music 音源插件

把 [SyngUp/Hiro](https://github.com/SyngUp/Hiro) 接入 [Yuki](https://github.com/ydddj/yuki) 的完整实现：**一个 Yuki `source` 插件 + 一个独立运行的 Hiro Bridge**。

```
Yuki 发现页（搜索 / 试听 / 下载入库）
        │  /api/sources/search · /api/sources/preview · /api/sources/import
        ▼
hiro-apple-music 插件（Yuki command 运行时）
        │  HTTP + X-Hiro-Bridge-Token
        ▼
Hiro Bridge（独立容器，持有 Hiro 登录会话、下载队列与缓存）
        │  subprocess: hiro run <apple-music-url> -o <file> --quality ...
        ▼
Apple Music（使用你自己的订阅账号；Hiro 负责获取密钥并解密）
```

## 为什么拆成插件 + Bridge

- Yuki 的插件包只能上传**插件自身文件**，不能把 Python 3.11、Hiro 的依赖（cryptography / httpx / numpy / kotone）、ffmpeg 和 Apple Music 登录会话一起塞进 Yuki 容器。
- Hiro 需要 Apple ID 登录、设备身份和 2FA，还要长期保存 `session.json`。把这些放在独立 Bridge 容器中，Yuki 插件自身**不保存 Apple 密码、Cookie 或会话**，只保存 Bridge 地址与一个访问令牌。
- **试听**直接返回 Apple 公开的 30 秒 `previewUrl`（iTunes Search API 自带，无需登录，速度快）。
- **完整导入**由 Bridge 调 `hiro run` 下载、解密并缓存音频；Yuki 从 Bridge 的 `/file/<token>` 地址取回音频，再交给 Core 完成入库、打标、去重与飞牛兼容流程。

> 适用对象：已拥有 Apple Music 订阅、并希望把「发现 / 下载入库」接到 Yuki 的用户。完整音频只能在你自己合法订阅账号的授权范围内保存；项目不提供任何绕过订阅的机制。

## 目录结构

```
hiro-yuki-plugin/
├── build.py                         # 构建 Yuki 插件包 dist/hiro-apple-music-0.1.0.tar.gz
├── yuki-plugin/                     # 上传到 Yuki 的插件源码
│   ├── plugin.json                  # capability: source + ui；supported_actions: source.search / source.resolve / source.health
│   ├── main.py                      # 纯标准库；只与 Bridge 通信
│   └── web/{index.html,app.js}      # 插件扩展页：Bridge 健康检查与使用步骤
├── bridge/
│   ├── bridge.py                    # Hiro Bridge（纯标准库 HTTP 服务 + 调用 hiro CLI）
│   ├── Dockerfile                   # 基于 python:3.12-slim + ffmpeg + Hiro 固定提交
│   ├── docker-compose.example.yml   # 复制为 docker-compose.yml 后修改两处即可
│   └── requirements.txt
├── tests/
│   ├── fake_hiro.py                 # 测试用假 HIRO_BIN（不会访问 Apple）
│   └── test_integration.py          # 12 个端到端测试（假 iTunes + 假 Hiro + 真 Bridge + 真插件进程）
└── dist/
    ├── hiro-apple-music-0.1.0.tar.gz
    ├── SHA256SUMS
    └── index.json
```

## 一、部署 Hiro Bridge

前置条件：

- 一台能运行 Docker 的机器（与 Yuki 同一台 NAS/主机最方便），Yuki 容器能够访问它的 `8765` 端口。
- Apple Music 订阅账号。首次需要交互式输入密码与双重认证验证码，因此要能执行 `docker compose exec -it`。
- 本机已有 Hiro 会话的用户，也可以直接把原 `state/` 目录内容复制到 Bridge 数据卷的 `hiro-state/` 目录后跳过登录步骤（注意文件权限 `0600`，宿主用户需与容器内 UID 10001 对应或仅通过 `docker cp` 复制）。

```bash
cd hiro-yuki-plugin/bridge
cp docker-compose.example.yml docker-compose.yml
# 编辑 docker-compose.yml：
#   HIRO_BRIDGE_TOKEN      改成至少 24 位的随机字符串（不要用示例值）
#   HIRO_PUBLIC_BASE_URL   改成 Yuki 容器能访问到的地址，例如 http://192.168.1.100:8765
#   HIRO_SEARCH_COUNTRY    默认 auto：自动读取 Hiro 登录会话的账号区域；也可显式填 US / TW / HK

docker compose up -d --build
docker compose logs -f hiro-bridge
```

生成随机令牌可以用：

```bash
openssl rand -hex 24
```

### 首次登录 Hiro（在 Bridge 容器内完成）

```bash
# 1. 生成设备身份（只做一次）
docker compose exec -it hiro-bridge \
  hiro device new --username '你的AppleID邮箱' --state /data/hiro-state

# 2. 账号登录；按提示输入密码和双重认证验证码
docker compose exec -it hiro-bridge \
  hiro login --email '你的AppleID邮箱' --state /data/hiro-state

# 3. 确认 Bridge 状态（把 TOKEN 换成你设置的 HIRO_BRIDGE_TOKEN）
curl -sS -H "X-Hiro-Bridge-Token: TOKEN" http://192.168.1.100:8765/health | python3 -m json.tool
```

`/health` 中应看到：

- `"hiro_available": true`，`hiro_version` 类似 `hiro 0.1.1`
- `"state_ready": true`
- `"search_country"` 与 `"default_quality"` 符合预期

如果还没登录，`state_ready` 为 `false`，Bridge 仍可提供**公开片段试听**，但完整下载会失败。

> 说明：`hiro login` 默认会初始化/更新云资料库；如果不希望初始化，可追加 `--no-library-init`（只保存会话）。登录失败、设备槽位已满等排障请参考 Hiro 仓库 README；本项目的 `bridge/requirements.txt` 与 Dockerfile 固定了 Hiro 提交 `66683851702b6b3660b2b15ea63a2a1fa48b213a`。

### Bridge 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HIRO_BRIDGE_TOKEN` | 必填 | 插件访问令牌；插件配置中的 `bridge_token` 必须一致 |
| `HIRO_BRIDGE_BIND` / `HIRO_BRIDGE_PORT` | `0.0.0.0` / `8765` | 监听地址与端口 |
| `HIRO_PUBLIC_BASE_URL` | 无 | 返回给 Yuki 的文件 URL 前缀；留空时用请求的 `Host` 头。跨容器/反向代理时务必显式设置 |
| `HIRO_STATE_DIR` | `/data/hiro-state` | Hiro 的 `--state` 目录（设备身份、会话、证书缓存） |
| `HIRO_CACHE_DIR` | `/data/hiro-cache` | 解密后音频缓存、任务记录、搜索轨迹 |
| `HIRO_BIN` | `hiro` | Hiro 可执行文件路径或命令名 |
| `HIRO_EXTRA_ARGS` | 空 | 追加给 `hiro run` 的额外参数，例如 `--no-artwork --no-lyrics` |
| `HIRO_SEARCH_COUNTRY` | `auto` | 自动从 Hiro 的 `session.json`/`store.json`/`device.json` 读取账号商店区域（例如 `143441-1,31` → `US`）；也可显式填 `US` / `TW` / `HK` 等 |
| `HIRO_SEARCH_LANG` | 空 | iTunes Search API 的 `lang`，例如 `en_us` / `zh_cn` |
| `HIRO_QUALITY` | `hi-res` | 默认音质：`alac` / `hi-res` / `aac` / `atmos` / `ac3`；`hi-res → alac → aac` 在 Hi-Res 无变体时自动回退 |
| `HIRO_OUTPUT_FORMAT` | `flac` | `flac`（默认，用 ffmpeg 将 ALAC 无损转封装为 FLAC，满足 Yuki 的 `FLAC 无损` 底线）或 `source`（保留 Hiro 原始 M4A/ALAC） |
| `HIRO_WORKERS` | `8` | 同时执行的 Hiro 下载任务数（1–8）。Yuki 对单次音频下载有 20 秒硬超时，批量下载时需要足够的并发避免排队超时 |
| `HIRO_FILE_WAIT_SECS` | `240` | Yuki 请求 `/file/<token>` 时等待 Hiro 完成的最长秒数 |
| `HIRO_JOB_TIMEOUT_SECS` | `600` | 单个 `hiro run` 子进程超时 |
| `HIRO_MAX_ATTEMPTS` | `2` | 同一曲目失败后再次 resolve 时最多尝试次数 |
| `HIRO_CACHE_MAX_GB` | `20` | 解密缓存总大小上限，超出按最旧文件清理 |
| `HIRO_CACHE_TTL_HOURS` | `168` | 缓存保留时间（7 天） |
| `HIRO_ITUNES_BASE` | `https://itunes.apple.com` | 仅用于测试时替换成假 iTunes 服务 |

镜像构建：

```bash
docker build -t hiro-bridge:0.1.0 bridge/
```

## 二、安装并配置 Yuki 插件

### 方式 A（推荐）：添加本仓库为 Yuki 自定义插件源（一键安装与更新）

1. 管理员登录 Yuki →「插件中心 → 插件商店 → 管理插件源」→「新增自定义插件源」。
2. 填入本仓库根目录的 `catalog.json` 地址（`https://raw.githubusercontent.com/anlostyle/hiro-yuki-plugin/main/catalog.json`），保存并启用。
3. 在插件商店中找到 **Hiro · Apple Music 音源**，点击「安装」即可；后续发布新版本时，直接在插件中心点击「更新」即可自动校验 SHA-256 并升级。

### 方式 B：手动上传安装包

1. 从本仓库 Releases 下载最新 `hiro-apple-music-<version>.tar.gz`（或本地执行 `python3 build.py` 构建）。
2. 管理员登录 Yuki →「插件中心 → 上传安装包」→ 选择 `.tar.gz` →「上传并安装」。

### 配置插件

1. 在「已安装」中启用 **Hiro · Apple Music 音源**。
2. 打开插件「配置」，填写：

   | 字段 | 示例 | 说明 |
   | --- | --- | --- |
   | `Hiro Bridge 地址` (`bridge_url`) | `http://192.168.1.100:8765` | Yuki 容器能访问的 Bridge 基址，不带结尾 `/` |
   | `Hiro Bridge 访问令牌` (`bridge_token`) | `openssl rand -hex 24` 的结果 | 与 Bridge 的 `HIRO_BRIDGE_TOKEN` 一致；Yuki 以 secret / writeOnly 方式保存 |
   | `iTunes 搜索商店` (`search_country`) | `auto` | 推荐 `auto`：Bridge 自动读取 Hiro 登录会话的账号商店区域；也可显式填 `US` / `TW` / `HK`。搜索返回的曲目链接/ID 必须属于该账号区域，否则 Hiro 会报 `This song is currently unavailable` |
   | `默认音质` (`default_quality`) | `hi-res` | `alac` / `hi-res` / `aac` / `atmos` / `ac3` |
   | `Bridge 请求超时` (`timeout_secs`) | `20` | 仅搜索与 resolve 的 HTTP 超时，3–60 秒 |

3. **允许 Yuki 访问私有地址的 Bridge**：如果 `bridge_url` 是 `192.168.x.x`、`10.x.x.x`、`172.16-31.x.x` 或 localhost 等私有/回环地址，需要给 **Yuki 容器**增加环境变量并重启：

   ```yaml
   services:
     yuki:
       environment:
         - YUKI_ALLOW_PRIVATE_OUTBOUND=true
   ```

   Yuki 下载器会对 `source.resolve` 返回的 `download_url` 做 SSRF 校验；默认会拦截私有地址并报 `resolved download URL blocked by SSRF guard`。开启后即可从局域网 Bridge 取文件。

   - 如果不希望开启该开关：把 Bridge 暴露到 Yuki 可访问的 **公网 HTTPS 域名**（反向代理到 `8765`，并在 Bridge 设置 `HIRO_PUBLIC_BASE_URL=https://你的域名`），这样返回的 URL 是公网 HTTPS，不触发私有地址拦截。
   - `source.resolve` 的下载 URL 仅由 Bridge 生成，令牌是 32 位 HMAC 十六进制串，不包含 Bridge 访问令牌，也不会过期（缓存清理或手动清缓存后失效）。

5. 打开插件的扩展页，点击「重新检测」：应显示 **Bridge 已就绪**（`hiro_available=true`、`state_ready=true`）。

## 三、在 Yuki 中使用

1. 进入「发现」页，在音源下拉框选择 **Hiro · Apple Music 音源**（或保留“全部已启用音源插件”）。
2. 输入曲名 / 艺人 / 专辑关键词，回车搜索。插件把 `source.search` 发给 Bridge；Bridge 查询 iTunes Search API 并返回候选。
3. 点击曲目上的 **试听**：Yuki 请求 `source.resolve`（`preferred_quality: "standard"`）→ Bridge 返回 Apple 公开 30 秒 `previewUrl` → 即时试听，不消耗 Hiro 登录会话。
4. 点击 **下载入库**（单曲或批量勾选）：Yuki 请求 `source.resolve`（`preferred_quality` 来自发现页的音质选择）→ Bridge 把任务交给 Hiro → 返回 Bridge 文件 URL → Yuki 的下载器读取该 URL（首次需要等待 Hiro 完成下载/解密，HTTP 响应会保持到文件就绪）→ 由 Core 完成入库与去重。
5. 如果所选曲目在本地曲库已存在，Yuki 会按其下载策略跳过或保留；插件的 `source.resolve` 仍会正常返回文件 URL。

### 音质映射

| Yuki 发现页偏好 / `preferred_quality` | Bridge 传给 Hiro 的 `--quality` |
| --- | --- |
| `standard` / `preview` / `purpose=preview` | 不调用 Hiro，直接返回 Apple 公开试听片段 |
| `hires`，或 `min_quality_floor=hires` | `hi-res` |
| `flac` / `lossless` / `alac` | `hi-res`（Hiro 的最高无损档；避免 Yuki「仅 Hi-Res」底线门禁拒绝普通无损） |
| `320k` / `128k` / `aac` / 其他 | `aac` |
| 未提供 | 插件配置的 `default_quality`，再缺省为 `alac` |

Yuki 的「无损底线门禁」在插件 `source.resolve` 请求里只传递 `preferred_quality`，不会传递 `min_quality_floor`（已在真实 Yuki 0.14.8 的 resolve 请求中确认）。因此当 Yuki 首选 `flac` / `lossless` 时，Bridge 统一请求 Hiro 的最高无损档 `hi-res`：曲目有 Hi-Res 时产出 ALAC Hi-Res，能通过「仅 Hi-Res」底线；曲目没有 Hi-Res 时由 Hiro 回退，Yuki 的无损底线仍可接受，而「仅 Hi-Res」底线会按设计拒绝。若希望强制降级，可在 Bridge 的 `HIRO_EXTRA_ARGS` 或插件 `default_quality` 中调整。32 位/192 kHz 的 ALAC 单曲可能非常大（实测 4.5 分钟曲目约 193 MB），批量下载前请留意空间，或改用 `320k` 偏好获得 AAC。

**FLAC 底线与输出格式**：真实 Yuki 0.14.8 的 `flac` 底线要求探测到的 codec 必须是 FLAC；Hiro 原生的 ALAC（即使 `L6_HIRES`）会被 `quality floor 'flac' rejected staged audio: probed codec='alac'` 拒绝。因此 Bridge 默认 `HIRO_OUTPUT_FORMAT=flac`，在 Hiro 解密后用 ffmpeg 无损转封装为 `.flac` 再交给 Yuki；`aac` 回退保留有损 M4A。若只想保留 Hiro 原始容器，可设为 `source`，但需把 Yuki 底线改成 `lossless` 或 `any`。

**批量下载与 20 秒超时**：Yuki 下载音频文件的硬超时是 20 秒，Bridge 的 `/file/<token>` 在文件未就绪时会等待 Hiro 完成；批量 20 首同时下载时若 worker 数太少，排队时间会超过 20 秒，Yuki 会判定源失败并不断换源/重新搜索，形成循环。默认 `HIRO_WORKERS=8`（可根据 NAS CPU 核数与内存调整），并把缓存提高到 20 GB / 7 天，让后续换源重试能直接命中已解密缓存。

## 四、协议与实现细节

### `source.search`

插件 → Bridge `GET /search?q=<query>&limit=<1–30>&country=<CC>`：

```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "id": "itunes:535824738",
        "ref_id": "itunes:535824738",
        "plugin_id": "hiro-apple-music",
        "title": "晴天",
        "artist": "周杰倫",
        "artists": ["周杰倫"],
        "album": "葉惠美",
        "duration_ms": 269747,
        "cover_url": "https://is1-ssl.mzstatic.com/.../600x600bb.jpg",
        "platform": "apple_music",
        "platform_label": "Apple Music",
        "qualities": ["alac", "hi-res", "aac"]
      }
    ],
    "platforms": [{"id": "apple_music", "label": "Apple Music"}],
    "errors": []
  }
}
```

- `ref_id` 固定为 `itunes:<trackId>`；`source.resolve` 时 Bridge 用 iTunes `lookup` 获取 `trackViewUrl` 与 `previewUrl`，并在内存/JSON 中缓存。
- `cover_url` 把 `100x100bb` 升级为 `600x600bb`；Yuki 自己的封面代理会再处理图片大小限制。
- `search_type` 被忽略：本音源始终按单曲返回候选（Yuki 的专辑/歌手/歌单标签页也会显示这些可下载歌曲）。

### `source.resolve`

插件 → Bridge `POST /resolve`，请求体包含 `ref_id`、`title`、`artist`、`artists`、`album`、`duration_ms`、`preferred_quality`、`min_quality_floor`、`purpose`、`preview_only`。Bridge 返回的 `data` 包含：

- `download_url`（必需）：下载模式为 `HIRO_PUBLIC_BASE_URL/file/<32位token>?name=<filename>`；预览模式为 Apple `previewUrl`。
- `stream_url` / `preview_url`、`mime_hint: "audio/mp4"`、`file_ext: "m4a"`、`filename`、`title` / `artist` / `artists` / `album` / `duration_ms` / `cover_url`。
- `quality`、`quality_label`、`qualities`、`resolved_by_plugin_id: "hiro-apple-music"`、`expires_in_secs`、`requires_custom_headers: false`。
- 下载模式额外带 `job_status` 与 `job_progress.file_url`（便于排障）。

安全限制：

- Bridge 只接受 `ref_id` 为 `itunes:<数字>`、纯数字 `trackId`，或主机为 `music.apple.com` / `itunes.apple.com` 的 **HTTPS** URL；拒绝任意第三方 URL 作为下载源，防止把 Bridge 当成开放代理。
- `/search`、`/resolve`、`/health` 需要 `X-Hiro-Bridge-Token`（或 `Authorization: Bearer`），使用常量时间比较；文件 URL 使用单独的 32 位 HMAC 令牌。
- 文件接口支持 `Range` / `HEAD`，Range 请求返回 `206` 与 `Content-Range`；不存在的令牌返回 `404`；未完成/失败时分别返回 `502/504` 并携带结构化错误。
- `hiro` 子进程的输出/错误在写回响应与日志前会脱敏 Bridge 令牌；插件与 Bridge 的错误响应都不会包含令牌。
- 解限输入：请求体 ≤256 KiB，搜索关键词 ≤200 字符，`limit` 1–30，iTunes 响应 ≤8 MiB，插件 stdio ≤2 MiB。

### 缓存与任务

- 缓存键：`sha256(trackViewUrl + "\n" + quality)[:24]`；相同曲目 + 相同音质只下载一次。
- 下载任务状态：`queued → running → ready | error`，记录在 `HIRO_CACHE_DIR/jobs.json`；Bridge 重启时未完成任务会标为 `error`，下次 resolve 会重试（受 `HIRO_MAX_ATTEMPTS` 限制）。
- 文件 URL 第一次被 Yuki 请求时，如果 Hiro 仍在运行，Bridge 会阻塞等待（轮询 200ms，最长 `HIRO_FILE_WAIT_SECS`）再开始传输；之后命中缓存立即返回。
- 缓存清理：超过 `HIRO_CACHE_MAX_GB` 或 `HIRO_CACHE_TTL_HOURS` 的 ready 文件会被删除并把任务标为 `error`（提示“缓存已清理，请重新导入”）；孤儿文件与临时工作目录会被清理。
- 默认将 Hiro 输出放在临时 `work/<key>/output.m4a`，成功后 `os.replace` 到 `files/<key>.m4a`，避免 Yuki 读到半成品。

## 五、测试与验证

```bash
cd hiro-yuki-plugin
python3 build.py
python3 -m unittest discover -s tests -v
```

测试内容（12 个端到端用例）：

- 插件包结构与 SHA-256、manifest 字段（`source` 能力、`supported_actions`、空 `requested_scopes`、secret 配置项）。
- Bridge `/health` 鉴权、Hiro 版本探测、`state_ready` 变化。
- 插件 `source.search` 的候选映射、`limit`、商店参数、空查询错误、错误令牌脱敏。
- `source.resolve` 预览模式：直接返回公开 `previewUrl`，不调用 Hiro；获取预览片段。
- `source.resolve` 下载模式：`alac` / `hi-res` 映射，Hiro 参数校验（`--quality`、`--state`、`--overwrite`、`--no-sidecars`），文件 200 / Range 206 / HEAD，重复 resolve 缓存命中不重复调用 Hiro。
- 拒绝非 Apple URL、未知 trackId、路径穿越令牌；Hiro 失败时 502 错误与有界重试。

额外验证：

- 用真实 iTunes Search API 跑通 Bridge `/search` 与预览 `/resolve`：`q=晴天 周杰倫&country=TW&lang=zh_cn` 返回 2 个候选（`晴天`、`晴天 (Live)`），预览解析返回 Apple `audio-ssl.itunes.apple.com` 的试听 URL。
- `docker build -t hiro-bridge:0.1.0 bridge/` 构建成功；容器内实际安装的是上游 `hiro 0.1.1`。启动容器后 `/health` 返回 `hiro_available: true`、`hiro_version: "hiro 0.1.1"`，真实 iTunes 搜索与插件 `source.search` / `source.resolve`（预览）均跑通。未登录状态下触发下载时，Hiro 子进程按预期返回缺少 `device.json` 的错误，Bridge 将其转为结构化 502 `download_failed` 并脱敏。
- 在官方 `ghcr.io/ydddj/yuki:0.14.8` 临时容器中验证：把构建后的 `hiro-apple-music/` 放进 `/data/plugins/` 并重启后，`GET /api/plugins` 正常列出插件：`capabilities: ["source","ui"]`、`supported_actions: ["source.search","source.resolve","source.health"]`、`runtime: command`、`ui` 配置与 manifest 均被识别。
- 当前验证环境没有 Apple Music 账号，无法真实执行 Hiro 登录与解密；桥接与文件流转用 `tests/fake_hiro.py` 模拟。真实使用时，第一次下载耗时取决于你的 Hiro/Apple 网络会话，可用 `docker compose logs -f hiro-bridge` 观察任务状态。
- 临时 Yuki 容器未激活安装授权，因此未能通过真实 Yuki 的 `/api/sources/*` 路由触发本插件的 dispatch；该部分协议依据 Yuki 0.14.8 的插件契约（`source.search` / `source.resolve`）与公开前端请求字段实现，插件侧行为由端到端测试覆盖。

## 六、故障排查

| 现象 | 处理 |
| --- | --- |
| 插件扩展页显示“Bridge 不可达” | 确认 `bridge_url` 可被 Yuki 容器访问；`docker compose ps`；`curl /health` 用令牌测试 |
| 401 `无效的 Hiro Bridge 访问令牌` | 插件 `bridge_token` 与 `HIRO_BRIDGE_TOKEN` 不一致 |
| `Hiro 可执行文件不可用` | Bridge 容器构建失败或 `HIRO_BIN` 错误；`docker compose logs hiro-bridge` 查看 pip 安装日志 |
| `state_ready: false` | 在 Bridge 容器内用**相同的 `--state /data/hiro-state`** 完成 `hiro device new` 与 `hiro login` |
| Yuki 导入时报 `resolved download URL blocked by SSRF guard` | 给 Yuki 容器加 `YUKI_ALLOW_PRIVATE_OUTBOUND=true` 并重启；或把 Bridge 暴露为公网 HTTPS 反代并设置 `HIRO_PUBLIC_BASE_URL` |
| 第一次下载失败 / 超时 | 看 Bridge 日志与 `/jobs`；调大 `HIRO_FILE_WAIT_SECS` 与 `HIRO_JOB_TIMEOUT_SECS`；Hi-Res 曲目耗时更长 |
| 预览报“没有可用的 Apple 公开试听片段” | 该曲目 iTunes 未提供 `previewUrl`；换一首曲目试听，或直接尝试下载入库 |
| 搜索 0 结果 | 换 `search_country`（`TW` / `HK` / `US` / `JP`）；iTunes Search API 各商店可搜内容不同。`CN` 商店的搜索接口可能不返回结果 |
| 下载后标注/文件名不对 | Hiro 默认会写元数据与封面；Yuki 入库时会读取文件内嵌标签；可在 `HIRO_EXTRA_ARGS` 调整 Hiro 的 `--no-artwork` / `--no-lyrics` / `--name-template` 等 |

## 七、许可与责任说明

- 上游 [SyngUp/Hiro](https://github.com/SyngUp/Hiro) 使用 **AGPL-3.0-only**；本项目的 `bridge/` 代码通过子进程调用 Hiro 并在 Docker 镜像中安装 Hiro，整体按 **AGPL-3.0-only** 发布。重新分发镜像或修改后的 Bridge 时需遵守 AGPL 的源码提供义务。
- `yuki-plugin/` 与 `bridge/` 均不包含任何 Apple 私有密钥、证书或账号凭据；登录状态只存在于你的 `HIRO_STATE_DIR` 数据卷中。
- Hiro 与 Apple Music 的使用须遵守 Apple 服务条款及适用法律；请仅保存在你个人合法订阅账号权限范围内的内容。Yuki 的官方插件目录明确不收录商业流媒体音源插件，本项目属于第三方自行部署的插件，责任由部署者自行承担。
