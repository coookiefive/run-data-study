# 步道乐跑 · 协议提交经验总结（分享版）

> 环境：本目录 `tools/submit`（解压后从 `run-data-study` 根目录运行 `python tools\submit\daily.py ...` 也可以）
> 相关入口：`daily.py`（一键生成+提交）、`lp_gen.py`（轨迹/字段生成）、`lp_client.py`（签名/请求/OSS）、
> `session_from_mmkv.py` / `session_pick.py`（token 提取）、`submit.py`（probe/gen/send 子命令）。

---

## 一、数据契约（最容易出错的部分）

| 字段 | 要求 |
|---|---|
| `start_time` / `end_time` | 均用 epoch 秒；`end_time - start_time == time`；`start_time` 必须在当天 00:00 之后；`end_time` 距当前现实时间不能太远（`--end-now` 取执行前 60 秒） |
| `time` | 秒；由 `distance / speed` 算出；必须落在配速窗口内（3′00″ ~ 5′30″/km） |
| `distance` | 字符串 `"19.6"` 格式（服务端按此比对） |
| `log_data` | 数组 `{a:lat, o:lng, s, b, c, d:"epoch_ms delta_idx"}`，采样间隔 4~5 s |
| `file` / `step_num` | 同一轨迹推导；步频 170~185 合理（踩过 84 的坑） |
| 打卡点 | `time` 用 **epoch 秒**（`--cp-epoch`）；必须落在半径 30 m 内且是轨迹实际经过的点 |
| 上传文件 | OSS bucket `lptiyu-ps816`，先 put 再 `stopRunV278` 引用 |

---

## 二、服务端校验规律（踩出来的）

1. **打卡点异常** = 打卡点坐标不在轨迹上（最初椭圆圈被 pts 抽取半径坑过）或 time 不是 epoch（相对秒会被当 1970 年）。
2. **「跑步记录当天内上传才有效」**：记录可入库但不关联成绩；仅限当天。`--end-at` 补历史日期只能拿到 `record_status=0`。
3. **「当天关联成绩次数已达到上限」**：`--end-now` 直接提交时配额仍在生效，所以「跑完留到明天」没意义。
4. **「登录信息失效」** 有两种：token 真过期（需重登），或 **uid 与 token 不匹配**（session 文件的 uid 是另一个人），后者最容易误判。
5. 轨迹按 `log_max_distance=100 m` 采样，点太密没用；`random_distance=300`、`point_max_distance1/2` 决定打卡点分配，只在拉到的 `point_list` 里选最近的点。

---

## 三、账号与 session

- token 来源：手机 `/data/data/com.tencent.mm/files/mmkv/AppBrandMMKVStorage*`（明文，需要 root）。
- **每个微信账号 / 小程序一个 MMKV 文件**：必须扫全部 `AppBrandMMKVStorage*` 再按 `"uid":<数字>` 过滤，不能只认固定文件名。
- 一个 MMKV 文件里有多条历史 token，取最新的一批并用 `user_info` 验活。
- session 的 `uid`、`student_num`、`school_id`、`class_id` 都参与签名/校验，换 token 时这些字段要一起换。
- 任何「新 token / 换号」操作，先做一次 `user_info` / `beforeRunV260` 验证。

```powershell
# 提取（会覆盖 session.json，默认按 uid 过滤）
python session_from_mmkv.py --out session.json
# 换号：先建好带 uid 的 session 文件再抽
python session_from_mmkv.py --out session_<你的uid>.json --uid <你的uid>
```

---

## 四、工具链的坑

| 坑 | 修法 |
|---|---|
| 跑 `lp_client` 报缺 cryptography | 用 Python 3.10+，并 `pip install cryptography`（见 requirements.txt） |
| VPN 下域名解析到 198.18 fake-ip 导致 API/OSS 超时 | 设 `LP_RESOLVE`、`LP_OSS_IP`、`LP_BIND_IP` 三个环境变量直连真实 IP（不是所有人都需要） |
| 提交前刷新 token 把 `session.json` 覆盖 | `session_from_mmkv` 调用必须带 `--out <当前session> --uid <当前uid>` |
| 打卡点核对用相对秒导致越界 clamp | `verify_checkpoints` 兼容两种时基 |
| 腾讯路线 API 超时回退椭圆 | 可用 `--vertices` 手动指定；不影响成绩，只影响轨迹拟真 |
| 每天 jitter 改变速度使里程/时长微调 | 要固定加 `--no-jitter` |

---

## 五、标准 runbook

```powershell
cd <解压目录>\tools\submit
$env:PYTHONIOENCODING='utf-8'
# 一般网络不需要下面三行；仅当解析到 198.18.x 或超时才用：
# $env:LP_RESOLVE='api3.lptiyu.com=<服务器 IP>'
# $env:LP_OSS_IP='<OSS IP>'
# $env:LP_BIND_IP='<本机网卡 IP>'

# 1) 拉 token（可选，daily 会自动刷新）
python session_from_mmkv.py --out session.json

# 2) 真实等待提交（正式）
python daily.py --distance 19.6 --speed 13.4 --cp-epoch --real

# 2') 立即提交（测试 / 抢当天配额）
python daily.py --distance 19.6 --speed 13.4 --cp-epoch --end-now

# 3) 只看核对结果不提交
python daily.py --distance 3.0 --speed 13.4 --cp-epoch --dry-run
```

- 先 `--dry-run` 看核对与预检输出，再真交。
- 生成的 `runs/daily-*/prefab.json` 与 `receipt.json` 留着回查。
- 一天一次；同账号重复提交前先看配额。
- 换账号：`--session session_<uid>.json`，不要改老的 `session.json`。

---

## 六、一句话方法论

没有玄学「绕过」，只有**把客户端该做的每件事都做一遍**——
时间自洽、里程=轨迹积分、打卡点在轨迹上且时刻正确、步频步幅同源、陀螺补传、当天提交。
细节编错，服务端就在对应校验上拦你。
