# 预制结果提交器（submit）

把一份**已经生成好的跑步记录**直接提交到步道乐跑后台，不走 GPS、不注入传感器。
协议层全部来自小程序包反编译（`D:\src`），设计文档见
[`../../docs/PROTOCOL-SUBMIT-DESIGN.md`](../../docs/PROTOCOL-SUBMIT-DESIGN.md)。

```
submit.py         CLI：selftest / probe / gen / send
session_extract.py 会话抽取 CLI：har / blob / local / scan / hook / selftest
lp_gen.py         记录生成（轨迹 + 步态 + 陀螺 + 60s 步数桶）
lp_client.py      协议层：AES、签名、请求、OSS 直传
lp_session.py     会话解析：JSON 遍历、正则旁证、HAR、二进制兜底
mock_selftest.py  本地 mock 蓝方，端到端自测（不触网）
hooks/session_hook.js  Frida 脚本（SharedPreferences / MMKV / appbrand storage）
```

依赖：Python 3.9+、`cryptography`（其余全用标准库）。生成端复用 `src/lepao` 的 `Track` / `geo`。

---

## 0. 五分钟上手

```powershell
cd tools\submit
$env:PYTHONIOENCODING="utf-8"

python submit.py selftest          # 环境自检，应全 [OK]
python session_extract.py selftest # 解析器自检，应 PASS

# 1) 拿 token（三选一）
python session_extract.py har  --file capture.har --out session.json
python session_extract.py blob --b64 "data= 后面那串" --out session.json
python session_extract.py hook --pull --out session.json

# 2) 探测：会话活着吗？跑区约束是什么？
python submit.py probe --session session.json --out runs/probe.json

# 3) 生成一份预制记录（--start 是结束时刻，取"现在-120 秒"）
$end = [DateTimeOffset]::Now.ToUnixTimeSeconds() - 120
python submit.py gen --constraints runs/probe.json --distance 2.0 --speed 8 `
    --start $end --out runs/demo/prefab.json

# 4) 看要发什么（不联网）
python submit.py send --session session.json --prefab runs/demo/prefab.json --dry-run

# 5) 真发
python submit.py send --session session.json --prefab runs/demo/prefab.json --session-start
```

`--start` 是**结束时刻**，取 `现在 - 120 秒`，让提交看起来像"刚跑完"。发完看
`runs/demo/receipt.json` 里的 `response` 与 `record_id`。

---

## 1. 先自检

```powershell
python submit.py selftest
```

期望输出全 `[OK]`：AES 往返、JS 值序列化、签名、密钥长度、生成器自洽（步频/步幅/桶数）。
再跑一次端到端（本地起 mock，不联网）：

```powershell
python mock_selftest.py
# 结论: PASS
```

它会验证 4 步调用序列、以及**服务端侧重算 sign 是否一致**（这是最容易错的一环：
签名是对「公共参数 + 业务字段」按 key 升序拼接 `k+v` 再拼盐做 MD5，且数组/对象要按 JS 的
`String()` 语义退化成 `1,2,3` / `[object Object]`）。

---

## 2. 会话（token 落地）

`session.json` 里的 `token` 只能从**已登录**的小程序里取（`wx.login` 的 code 换不出来）。
用 `session_extract.py` 抽取，四条路按可行性从高到低：

```powershell
python session_extract.py selftest                 # 本地夹具自测

# ① 抓包：代理导出的 HAR（最稳，一个请求就够）
python session_extract.py har   --file capture.har --out session.json

# ② 一段密文：从抓到的请求体里复制 data= 后面那串
python session_extract.py blob  --b64 "U2FsdGVk..." --out session.json

# ③ 文件层：adb pull 下来的 storage / SP / MMKV / DB（需要 root）
python session_extract.py local --path dump/ --out session.json

# ④ 直接扫设备：root 后 grep appbrand 目录，自动 pull 命中的文件
python session_extract.py scan  --serial 127.0.0.1:16384 --pkg com.tencent.mm com.lptiyu.tanke

# ⑤ Frida：抓 storage/SP/MMKV 的写入
python session_extract.py hook                      # 打印 frida 命令
frida -U -f com.tencent.mm -l hooks/session_hook.js --no-pause
python session_extract.py hook --pull --out session.json
```

抽取器认四种形态：明文 JSON、`data=` 密文、`token=xxx` 键值文本、二进制（MMKV/DB 里的可打印串）。
多来源命中会按"字段齐全度"合并，`--merge` 保留目标文件里已有的 `run_zone_id` 等字段。

抽完立刻验证：

```powershell
python submit.py probe --session session.json --out runs/probe.json
```

`probe` 里的 `UserInfo` 返回 `student_num` 一致就说明 token 活着；`beforeRunV260` 能出打卡点说明
跑区上下文也对上了。

> 微信侧注意：小程序 storage 落在 `MicroMsg/<hash>/appbrand/` 下，`grep -a` 才能扫到二进制里的明文；
> 安卓 App 侧（`com.lptiyu.tanke`）通常在 `shared_prefs/` 或 MMKV。两者抽出来的字段结构一致。

---

## 3. 探测（V0，只读）

```powershell
python submit.py probe --session session.json --out runs/probe.json
```

依次调 `getTimestampV278`（校时）、`UserInfo`（会话是否有效）、`beforeRunV260`（跑区/打卡/配速约束）、
`getOssSts`（凭证能不能拿）。`beforeRunV260` 的返回存成快照，下一步直接喂给生成器：

```powershell
python submit.py gen --constraints runs/probe.json --distance 2.0 --speed 8 --out runs/demo/prefab.json
```

---

## 4. 生成

```powershell
# 自定跑道顶点（lat,lng 顺序连线，顺时针或逆时针都行）
python submit.py gen --vertices "23.0481,113.4022;23.0483,113.4049;23.0462,113.4051;23.0460,113.4024" `
    --distance 2.0 --speed 8 --start 1765000000 --out runs/demo/prefab.json
```

产物 `prefab.json`：

| 字段 | 用途 |
|---|---|
| `body` | 提交体（除 `record_file` 外全部字段，字段名与蓝方一致） |
| `file_points` | 轨迹文件明文（`groupPoints` 结构），发送时才 AES 加密上传 |
| `gyr` | 陀螺文本，发送时单独上传 |
| `report` | 自检指标：里程/用时/配速/步频/步幅/桶数/闭合/陀螺采样 |

关键约束（生成器已内置）：

- **步频-步幅-配速三元一致**：`cadence ≈ 118 + 4.4×v(km/h)`，`stride = v / (cadence/60)`，
  8 km/h → 153 步/分、0.87 m；不会再出现 84 步/分那种 1.5 m 步幅。
- **60 s 桶**：`step_info = {"interval":60,"list":[...]}`，桶数 = `ceil(used_time/60)`，`step_num = Σlist`。
- **陀螺**：默认 50 Hz，主频 = 当步频，过弯段按轨迹曲率出 yaw 分量。
- **时间**：`start_time = 结束时刻 - used_time`，`end_time` 取 `--start`。

---

## 5. 提交

```powershell
# 先看要发什么（不联网、不上传）
python submit.py send --session session.json --prefab runs/demo/prefab.json --dry-run

# 真发：getOssSts → 上传轨迹 → stopRunV278 → gyroscope
python submit.py send --session session.json --prefab runs/demo/prefab.json --session-start
```

| 参数 | 作用 |
|---|---|
| `--session-start` | 提交前先调 `beforeRunV260`，让"开始/结束"成对（推荐开） |
| `--dry-run` | 只生成 `last_body.json`，不上传不提交 |
| `--force` | 预检不过也提交（调试用，不建议） |
| `--no-gyro` | 跳过陀螺补传 |

提交前会跑一遍预检：`end_time-start_time == used_time`、桶数、`step_num` 合计、`distance>0.2`、
步频 ≥140、步幅 0.55~1.35 m。任何一条不过就中止——**坏数据不出网**。

回执落在 `prefab.json` 同目录的 `receipt.json`，包含 `record_id`、服务端原始 `info` 话术与提交体。
`info` 是蓝方判据的黑盒字典，遇到没见过的就存档。

---

## 5.5 一键乐跑（daily.py）

不用填顶点、不用算配速，一条命令从会话直接跑到回执：

```powershell
python daily.py --distance 20            # 目标 20 km
python daily.py --distance 20 --dry-run  # 只看要发什么
python daily.py --distance 3.5           # 日常 3.5 km
```

它自动完成：

| 步骤 | 做什么 |
|---|---|
| 1 | 拉 `beforeRunV260`，读出跑区、打卡点、里程窗、配速窗、时间窗 |
| 2 | **自动排跑道**：用打卡点推出椭圆田径场（长轴=两打卡点跨度），推不出来就退到跑区内切矩形 |
| 3 | 速度取配速窗口偏慢端（本例 5′30″ 窗 → 11.5 km/h），保证步幅 ≤1.15 m |
| 4 | 结束时刻压进 `run_start_time~run_end_time` 且落在当天 |
| 5 | 生成 → 预检 → 提交 → 陀螺补传 → 回执归档 `runs/daily-<时间>/` |

长距离建议 `--gyr-hz 25`（默认），20 km 的陀螺文件约 4.7 MB；50 Hz 会到 9 MB+。

**每天不一样**：跑道按日期做种子，整条内缩 3~8 m、随机转 ±15°、中心漂 15 m 内——同一天可复现，跨天不同，避免连续几天跑同一条线被看出规律。

**token 过期自愈**：`beforeRunV260` 失败时自动调 `lp_refresh`（adb root → 装 CA → 起 mitmdump → 设代理 → 等你点一下小程序 → 撤销代理），成功就继续跑。关掉用 `--no-refresh`。

**定时**：可以挂到会话定时任务上，每天 21:00 自动跑 3.5 km 并回报结果。

结论会自动解读：

- `record_id` + 无 `record_failed_reason` → **有效成绩**
- 有 `记录已入库但 当天关联成绩次数已达到上限` → 数据合规，只是今天的名额用完了

---

- `end_time` 必须 ≤ 当前时间 − 30 s（提交瞬间"已经跑完"）；
- 默认建议延迟 1~10 分钟；蓝方允许最多 3 条待上传记录，延迟可以更长，但每日仅 1 条；
- 提交时间要落在 `beforeRunV260` 的 `time_rule_arr` 允许窗口内；
- 每天 ≤ 1 条，连续几天换跑道（与近 7 天轨迹重合 < 70%）。

---

## 6. 时机关

- `end_time` 必须 ≤ 当前时间 − 30 s（提交瞬间"已经跑完"）；
- 每天 ≤ 1 条；时间要落在 `time_rule_arr` 与 `run_start_time~run_end_time` 内；
- 蓝方口径：**有效跑步记录须在当天内上传**；
- 单日有配额（会返回"当天关联成绩次数已达到上限"），配额满了数据仍然合规、只是不关联成绩。

---

## 7. 已知未定项（需要实测确认，别再猜）

| # | 问题 | 怎么测 |
|---|---|---|
| 1 | `stopRunV278` 应答里 `record_id` 的确切位置 | 成功分支打印完整应答 |
| 2 | `step_info.list` 是 60 s 桶还是别的粒度 | 提一条 90 s 记录，看 `len(list)` 是 1 还是 2 |
| 3 | `gyr` 文件格式（本工具默认 `t,x,y,z` 每行）与是否被解析 | 提空文件/常数文件对比 `info` |
| 4 | 服务端是否解 `file` 与 `distance` 对账 | A/B 提交同 `distance` 不同轨迹 |
| 5 | `beforeRunV260` 与 `stopRunV278` 之间是否落"进行中"状态 | 对比开/不开 `--session-start` |

---

## 8. 文件与产物

```
tools/submit/
├── submit.py             CLI
├── session_extract.py    会话抽取 CLI
├── lp_gen.py             生成器
├── lp_client.py          协议层
├── lp_session.py         会话解析
├── daily.py              一键乐跑（拉约束→排跑道→提交→归档）
├── lp_refresh.py         token 过期自动重抓
├── mitm_lp.py            mitmproxy 插件：抓包即落 session.json
├── mock_selftest.py      本地端到端自测
├── hooks/session_hook.js Frida hook
├── session.example.json  会话模板
└── runs/<名字>/
    ├── prefab.json       生成结果
    └── receipt.json      提交回执
```

> 环境变量 `LP_API` / `LP_OSS` 可把接口指到本地 mock（`mock_selftest.py` 就是这么做的），
> 默认指向线上域名。


