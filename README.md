# 单区辅 DNS 演练台（Flask + Docker Compose）

一个用于值班演练的**单区辅助 DNS** 教学/演练系统：浏览器里改模拟主区、核对 SOA 序列号、发起/暂停/中断/重试区域传送、推进虚拟时钟，并向**本地真实 UDP DNS 服务**发 A 查询。传送未完成时辅区继续用**上一份完整区域**应答；虚拟时间越过 SOA `expire` 后一律返回 **SERVFAIL**；主辅 SOA 序列号相同则只续期，序列号变化则必须等新区**全部收齐后整区原子替换**再续期，断传可重试。

- 演练区：`example.test`（单区）
- Web 控制台：`http://localhost:8000`
- DNS UDP 服务：`localhost:5353/udp`（容器内监听 `0.0.0.0:5353`）

---

## 1. 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
```

启动后：

1. 浏览器打开 <http://localhost:8000>，即可看到演练控制台。
2. 宿主机直接发 UDP A 查询（任选其一）：

```bash
# 方式 A：仓库自带的零依赖小客户端（Python 标准库）
python3 scripts/dig_lite.py 127.0.0.1 5353 www.example.test A

# 方式 B：系统 dig（需安装 dnsutils / bind-utils）
dig -p 5353 @127.0.0.1 www.example.test A
dig -p 5353 @127.0.0.1 example.test SOA
```

3. 看日志 / 停止：

```bash
docker compose logs -f dns-drill
docker compose down          # 停止并删除容器（状态在内存，down 即重置）
```

端口映射：`8000/tcp`（控制台与 HTTP API）、`5353/udp`（DNS）。
构建镜像基于 `python:3.12-slim`，仅依赖 `Flask==3.1.3`；容器带 `HEALTHCHECK` 探测 `/healthz`。

可调环境变量（见 `docker-compose.yml`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WEB_PORT` | `8000` | Flask 监听端口 |
| `DNS_HOST` | `0.0.0.0` | UDP DNS 绑定地址 |
| `DNS_PORT` | `5353` | UDP DNS 端口 |
| `DNS_QUERY_TARGET` | `127.0.0.1` | 网页后端发起 UDP 查询的目标（容器内回环） |
| `TRANSFER_CHUNK_INTERVAL` | `0.7` | 模拟 AXFR 每个数据块的真实间隔秒数（调小加快演练） |

> 网页上的「发送查询」不是直接调函数：Flask 后端会用原始 UDP socket 向 `DNS_QUERY_TARGET:DNS_PORT` 发标准 DNS 报文并解析响应，因此页面查询与 `dig` 走的是同一条 UDP 服务路径。

## 2. 无 Docker 时本地运行

```bash
python3 -m pip install -r requirements.txt   # Debian 12 需加 --break-system-packages 或使用 venv
python3 run.py
# 控制台 http://127.0.0.1:8000 ，DNS UDP 127.0.0.1:5353
```

验证脚本（先启动服务，再另开终端）：

```bash
python3 scripts/smoke_test.py                      # 51 项端到端断言
WEB_BASE=http://127.0.0.1:8010 DNS_PORT=5354 \
  python3 scripts/smoke_test.py                    # 指向自定义端口
```

## 3. 推荐演练剧本（与页面第 ④ 区一致）

初始状态：主区与辅区 SOA serial 均为 `2026120101`，辅区已持有完整区域；虚拟时钟锚定 `2026-12-01 09:00:00 UTC`；默认 `refresh=600s / retry=120s / expire=1800s / minimum=60s`。

1. **基线应答**：页面查 `www.example.test A` → `NOERROR 10.0.0.11`（带 AA 位）。
2. **制造过期**：点「+30 分钟」（或自定义 `1860` 秒）使虚拟时间越过 expire 截止（09:30 UTC）→ 再查 → `SERVFAIL`，顶部徽章变红。
3. **同序列号续期恢复**：点「核对 SOA 并同步」→ 主辅 serial 相同 → 只刷新 `refresh/expire` 截止（expire 顺延到当前虚拟时间 +1800s）→ 查询恢复 `NOERROR`。
4. **改主区 + 序列号变化**：在主区表编辑 `www` 的 A 记录为 `10.0.0.99`（或新增记录/改 SOA），点「发布新版本（Serial +1）」→ serial 变 `2026120102`。
5. **传送中观察旧区**：点「核对 SOA 并同步」→ 任务拆成 `SOA 起始块 + 每条记录一个 RR 块 + SOA 结束块`（共 7 块），按节奏推进、进度条可见；传送期间查询仍返回旧 IP `10.0.0.11`。
6. **暂停 / 继续 / 中断 / 重试**：
   - 「暂停传送」：块计数冻结，UDP 仍答上一份完整区域；
   - 「继续」：从下一块继续；
   - 「中断传送」：任务置 `interrupted`，已收暂存块全部丢弃，**不提交**；
   - 「重试断传」：重新做 SOA 核对并从头传送；全部块收齐后在锁内**一次性原子替换** `committed` 区域、按新 SOA 续期，随后查询得到 `10.0.0.99`。
7. **断传叠加过期的恢复**：再次改记录（`10.0.0.100`）并发布（serial `…103`）、同步后立即中断；推进时钟越过当前 expire → 查询 `SERVFAIL`；点「重试断传」→ 新区提交并续期 → 恢复 `NOERROR 10.0.0.100`。
8. 「重置演练」随时把主区、辅区、虚拟时钟、传送任务、日志全部还原到初始状态。

## 4. 行为语义（与题目要求逐条对应）

| 要求 | 实现位置与行为 |
| --- | --- |
| Flask 演练页 | `app/web.py` + `templates/index.html` + `static/app.js`（原生 JS 轮询 `/api/state`，无外部 CDN） |
| 网页改模拟主区 | `POST /api/primary/soa`（SOA 字段校验）、`POST /api/primary/record`（新增/编辑 A、NS，A 校验 IPv4）、`POST /api/primary/record/delete`、`POST /api/primary/publish`（serial +1，uint32 回绕） |
| 发起同步 | `POST /api/sync`：先做 SOA 序列号核对并写 `last_check` 与事件日志 |
| 推进时钟 | `POST /api/clock/advance {seconds}`；虚拟时钟只由按钮改变，显示 UTC；预设 +5 分/+10 分/+30 分/+1 时/+6 时/+1 天 |
| 暂停 / 中断传送 | `POST /api/transfer/pause|resume|interrupt`；工作线程用 `threading.Event` 实现可中断的分块节奏与暂停门 |
| 重试断传 | `POST /api/transfer/retry`（对 `interrupted/failed` 任务重新走 SOA 核对+传送） |
| 向本地 UDP 服务发 A 查询 | `app/dnsserver.py` 真实 UDP socket 线程；页面 `POST /api/dns/query` 经 UDP 回环取响应；`scripts/dig_lite.py` / `dig` 可从宿主直连 5353 |
| 传送未完用上一份完整区域应答 | 传送全程只写任务暂存，`secondary.committed` 不变；`engine.dns_lookup` 始终读已提交区域 |
| 过期返回 SERVFAIL | `now >= expires_at`（含边界）时 `dns_lookup` 返回 rcode=2，`dnswire` 构造无答案的 SERVFAIL 响应 |
| 序列号相同即可续期 | `p_serial == committed_serial` → 以辅区已提交 SOA 的 refresh/expire 重置两个截止时间，日志记录 `same-renewed` |
| 序列号变了要收齐才整区替换并续期 | `p_serial > c_serial` → 快照主区并启动分块传送；只有 7/7（n/n）块完成后 `_commit_locked` 在锁内替换整个 committed 区域并重置定时器 |
| 断传可重试 | 中断后状态 `interrupted`、暂存废弃；重试生成新任务重新传送；`generation` 机制保证重置后旧线程不会提交 |

健康度四态：`serving`（未到 refresh）→ `refresh_due`（到 refresh 未核对，**仍正常应答**，页面琥珀色提醒）→ `expired`（过 expire，SERVFAIL）；`empty`（从未有完整区域）同样 SERVFAIL。

DNS 编解码（`app/dnswire.py`，纯标准库）支持 A/NS/SOA 的查询与响应、压缩指针解析、AA 位、RCODE（NOERROR/SERVFAIL/NXDOMAIN/REFUSED）。未知但属于本区的名字返回 NXDOMAIN；过期判定优先于存在性判定。

## 5. HTTP API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练控制台页面 |
| GET | `/healthz` | 容器健康检查 |
| GET | `/api/state` | 全量状态快照（时钟、主区、辅区、截止倒计时、传送任务、最近 200 条日志、端口配置） |
| POST | `/api/clock/advance` | `{"seconds": 1860}` |
| POST | `/api/clock/reset` | 重置整个演练 |
| POST | `/api/primary/soa` | 更新 SOA（serial/refresh/retry/expire/minimum/mname/rname） |
| POST | `/api/primary/record` | 新增或按 `id` 编辑记录 |
| POST | `/api/primary/record/delete` | `{"id": 4}` |
| POST | `/api/primary/publish` | serial +1 |
| POST | `/api/sync` | SOA 核对 → 续期或启动传送 |
| POST | `/api/transfer/pause` / `resume` / `interrupt` / `retry` | 传送控制 |
| GET/POST | `/api/dns/query` | `?name=www.example.test&type=A` 或 JSON `{"name":...,"type":"A"}`；后端真实 UDP 回环查询，返回 rcode 与解析后的应答 |

所有变更接口成功后返回最新 `/api/state` 同构快照；参数错误返回 `400 {"error": ...}`；UDP 超时返回 `504`。

## 6. 实测结果（本沙箱，2026-12-01）

本环境**没有安装 Docker / 容器守护进程**（无 `docker`、`podman`、`/var/run/docker.sock`，且无 root/sudo），因此未能在此沙箱内实际执行 `docker compose up`；已用**与容器相同的入口 `python run.py`**（宿主 Python 3.11.2 + Flask 3.1.3，即 `requirements.txt` 锁定版本；Docker 镜像为 python:3.12-slim，代码使用 `from __future__ import annotations`，无版本兼容问题）在 `0.0.0.0:8000` 与 UDP `5353` 上完整跑通，并对 `docker-compose.yml` 做了 YAML 结构校验。

自动化端到端套件 `scripts/smoke_test.py` 共运行两轮、均全部通过：第一轮对 `:8000/5353` 实例（修复 `api_route` 后的代码），第二轮对**磁盘上最终代码**启动的 `:8010/5354` 实例（`WEB_BASE`/`DNS_PORT` 指向备用端口）：

```
== 51/51 checks passed ==
ALL SMOKE CHECKS PASSED
```

覆盖：健康检查/页面/静态资源；基线 UDP A 与 SOA 应答（AA=1）；网页查询接口走真实 UDP；推进 1860s 后健康度 `expired`、原始 UDP 与网页查询均得 `SERVFAIL` 且无答案；同 serial 同步返回 `same-renewed`、expire 截止后移 1800s、查询恢复 `10.0.0.11`；发布 serial `2026120102` 后 7 块传送；传送中查询仍旧 IP；暂停后块计数冻结（1.3s 不增长）且 UDP 照常答旧区；中断后状态 `interrupted`、serial 仍为 `…101`、进度未满；重试完成后整区提交 `…102` 并答 `10.0.0.99`；第二轮 `…103` 断传叠加时钟过期 → SERVFAIL → 重试提交并恢复 `10.0.0.100`；事件日志包含核对/整区替换/中断/续期/SERVFAIL 关键事件。服务日志中无 traceback / 5xx。

手工过期—恢复实录（摘要，端口 8010/5354 实例）：

```
基线   www.example.test A -> NOERROR  www.example.test 300 IN A 10.0.0.11
+1860s health=expired remaining_expire=-60s expires_at=2026-12-01 09:30:00 UTC
过期   dig_lite -> flags=0x8582 rcode=SERVFAIL (no answer records)
同步   last_check=same-renewed health=serving serial=2026120101
       new expire deadline=2026-12-01 10:01:00 UTC remaining_expire=1800s
恢复   www.example.test A -> NOERROR  www.example.test 300 IN A 10.0.0.11
```

## 7. 做成了什么 / 余项

**已做成**：

- 完整可运行的单区辅 DNS 演练系统：Flask 控制台（状态卡、主区编辑、SOA/发布、传送控制、虚拟时钟、UDP 查询台、实时事件日志、分步演练指引、toast 与进度条）+ 进程内真实 UDP DNS 服务（手写报文编解码，A/NS/SOA）。
- 严格实现题目要求的状态语义：完整区优先、过期 SERVFAIL、同 serial 续期、异 serial 分块传送、收齐才原子整区替换并续期、暂停/继续/中断/重试、重置与代际隔离。
- Dockerfile + docker-compose.yml（端口、UDP 映射、健康检查、可调节奏）+ 零依赖宿主 DNS 客户端 + 51 项端到端冒烟脚本 + 本文档。
- 已在沙箱内实测全部关键路径（含两次全量 51/51 与手工过期/恢复实录）。

**余项 / 已知限制**：

1. 本沙箱无 Docker 运行时，Compose 启动路径未在本机实跑；在有 Docker 的机器上执行 `docker compose up --build -d` 即为交付启动方式（镜像构建需访问 PyPI 拉取 Flask）。
2. 区域传送是**进程内分块模拟**（按真实墙钟节奏投递块、可暂停/中断），没有实现真实 AXFR/TCP 53 报文；UDP 5353 上的 A/NS/SOA 应答是真实报文链路。若后续要接真实 BIND/Primary，可把 `engine` 的传送驱动替换为 dnspython AXFR 客户端。
3. 状态仅存内存，容器重启/`down` 后回到初始剧本；未做持久化与多用户/权限隔离（演练台定位为单机值班演练）。
4. DNS 服务只实现演练所需的 A/NS/SOA 与最小 RCODE；未做 EDNS、TCP、DNSSEC、TSIG 与真实 TTL 递减（响应 TTL 取记录配置值）。
5. Flask 内置服务器用于演练足够；若要长期部署，建议换成 gunicorn/waitress（UDP 线程随进程启动的结构不变）。
