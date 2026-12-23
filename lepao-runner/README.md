# 步道乐跑 · 一键提交工具（分享版）

把 `tools/submit` 从原仓库剥离出来的**独立可分享**版本：解压即可用，不依赖原仓库其他目录。
只包含生成/提交所需的脚本和 `src/lepao` 里被引用的两个纯数学模块（`geo.py`、`track.py`），
**不含任何账号 token、session、历史回执**。

> 仅供学习研究协议与数据格式使用；使用他人账号或代跑请自行确认符合学校与平台规则。

## 目录

```
run-data-study/
├─ README.md                 ← 本文件
├─ requirements.txt          ← 只有 cryptography
├─ 乐跑.bat                  ← 双击运行（Windows，调用 tools\submit\daily.py）
├─ src/lepao/{geo,track}.py  ← 轨迹几何依赖（原仓库 src/lepao）
└─ tools/submit/
   ├─ daily.py               ← 主入口：一键生成+提交（含配速/跑道/打卡点/预检）
   ├─ get_token.py           ← 从模拟器/真机自动取 token（MMKV / frida / mitm）
   ├─ submit.py              ← 子命令：selftest / probe / gen / send
   ├─ lp_gen.py / lp_client.py / lp_session.py
   ├─ road_track.py          ← 腾讯路线规划（--road，可选）
   ├─ session_from_mmkv.py / session_pick.py / pick_token.py / token_try.py / session_extract.py
   ├─ lp_refresh.py / mitm_lp.py / mitm_dump.py  ← 可选：自动抓新 token（需要 adb + mitmproxy）
   ├─ mock_selftest.py / demo_run.py             ← 本地 mock 自测，不联网
   ├─ session.example.json   ← session 模板
   ├─ README.md / EXPERIENCE.md ← 原仓库文档（路径已改写）
   └─ hooks/session_hook.js
```

## 快速开始（Windows / Python 3.10+）

```powershell
cd run-data-study
pip install -r requirements.txt

# 1. 自检（不联网）
python tools\submit\submit.py selftest
python tools\submit\mock_selftest.py        # 期望最后一行：结论: PASS

# 2. 准备你自己的 session.json（三选一）
#    a) 复制模板手动填：tools\submit\session.example.json → session.json
#    b) 模拟器/真机自动取（推荐）：在模拟器里登录微信并打开一次乐跑小程序，然后
#       python tools\submit\get_token.py --uid <你的uid> --out session.json
#       （见下方「模拟器获取 token」）
#    c) 抓包/HAR：python tools\submit\session_extract.py har --file capture.har --out session.json

# 3. 先干跑看看要发什么（不提交）
python tools\submit\daily.py --distance 3.5 --cp-epoch --dry-run

# 4. 正式提交
python tools\submit\daily.py --distance 3.5 --cp-epoch --end-now      # 立即提交
# 或按真实时长等待：python tools\submit\daily.py --distance 3.5 --cp-epoch --real
```

也可以直接双击根目录的 `乐跑.bat`，按提示输入里程与方式。

## 模拟器获取 token（推荐，无需真机）

适用 MuMu Player 12/15、LDPlayer 9、夜神等支持 adb root 的模拟器。

```powershell
# 1. 在模拟器里：装微信 → 登录你自己的微信 → 打开「步道乐跑」小程序并进入一次乐跑页
# 2. 确认设备在线（会自动尝试 127.0.0.1:16384 / 7555 / 5555 等常见端口）
python tools\submit\get_token.py --list-devices

# 3. 自动取 token 并验活（默认 MMKV 直读，adb root）
python tools\submit\get_token.py --uid <你的uid> --out session.json

# 可选：显式指定 adb / 设备
python tools\submit\get_token.py --adb D:\MuMuPlayer\nx_main\adb.exe --serial 127.0.0.1:16384

# 备选路线：frida hook（需自备 frida-server）/ mitmproxy 抓包（需系统证书）
python tools\submit\get_token.py --method frida
python tools\submit\get_token.py --method mitm

# 4. 验证
python tools\submit\submit.py probe --session session.json
```

脚本做的事：找 adb → 选/连模拟器 → `adb root` → 拉取 `/data/data/com.tencent.mm/files/mmkv/AppBrandMMKVStorage*`
→ 正则提取 token/uid/学号等字段 → 按 uid 过滤 → 逐个 `user_info` 验活 → 写回 `session.json`。

| 现象 | 处理 |
|---|---|
| `adb devices` 为空 | 启动模拟器并开 USB 调试；`--list-devices` 看提示的常见端口，用 `adb connect 127.0.0.1:<port>` |
| 找不到 adb | 用 `--adb <路径>` 或环境变量 `ADB`；MuMu 自带 adb 在安装目录 `nx_main\adb.exe` |
| 没找到 `AppBrandMMKVStorage*` | 小程序还没登录或没进过乐跑页；确认模拟器已开 root |
| 候选全是 FAIL | token 过期，在小程序里重新登录/点开一次乐跑页再重跑 |
| 多账号 | 必须用 `--uid` 指定要取哪个账号的 token |

## session.json 字段（用你自己的账号）

最小可用：`token`、`uid`、`student_num`、`card_id`、`school_id`、`term_id`、`course_id`、`class_id`。
完整模板见 `tools/submit/session.example.json`。
- `token` 只能从**已登录**的小程序里取（Storage 的 user 模块 / MMKV / 抓包），无法凭空生成。
- `uid` 与 `token` 必须属于同一账号，否则服务端报「登录信息失效」。
- **不要**把填好的 `session.json` 发给别人；它等同于你的登录态。

## 常见问题

| 现象 | 处理 |
|---|---|
| `ModuleNotFoundError: cryptography` | `pip install -r requirements.txt` |
| 提示「token 失效 / 登录信息失效」 | 重新从小程序取 token，并确认 uid 与 token 同一账号 |
| `daily.py` 报找不到 `lepao` | 确认在 `run-data-study` 解压目录内运行，且 `src/lepao/` 两个文件在 |
| 腾讯路线 API 超时 | 自动回退椭圆跑道，不影响提交；或加 `--vertices "lat,lng;lat,lng;..."` 手填 |
| 需要自动重抓 token | 需额外 `pip install mitmproxy`，并配好 adb/模拟器（见 `tools/submit/EXPERIENCE.md`） |

更详细的协议字段、校验规律、踩坑记录见 `tools/submit/EXPERIENCE.md` 与 `tools/submit/README.md`。
针对公大乐跑 / 公大跑者（学校 816）的上传说明见 [`docs/公大乐跑-数据上传说明.md`](docs/公大乐跑-数据上传说明.md)。
