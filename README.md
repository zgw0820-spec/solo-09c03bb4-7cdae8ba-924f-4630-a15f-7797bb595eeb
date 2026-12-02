# 交换机故障本地留存网页

网关与中心失联期间，在网关侧单进程留存新发生的交换机故障，恢复后由中心续读。

## 运行

```bash
docker compose up --build   # 打开 http://localhost:8000
```

无 Docker 时也可直接跑：`pip install -r app/requirements.txt && DATA_DIR=./data uvicorn main:app --workers 1`（在 `app/` 目录下）。

> 2026-12-02 修复后，已在本沙箱用 `requirements.txt` 锁定的同一版本
> （fastapi==0.165.0、uvicorn[standard]==0.55.0，Python 3.11）按 Dockerfile
> 的同一启动命令 `uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1`
> 实跑网页并完成录入/续读/重启验证。本沙箱本身没有 Docker 运行时（见文末
> 「未完成 / 注意事项」），Compose 路径只做了静态与等价命令验证。

## 接口

| 接口 | 说明 |
|---|---|
| `POST /faults` | 录入 `{device, summary}`，两项 UTF-8 字节合计 ≤ 1024（1 KiB），返回分配的序号 |
| `GET /faults?after=N&limit=L` | 续读：按同一窗口返回 N 之后最多 L 条（L≤64），并给出 `missed`（因覆盖漏掉的序号区间）、`window`、`next_after` |
| `GET /` | 值班员网页：录入表单（实时字节计数）+ 填最后读到的序号翻页 |
| `GET /stats` | 窗口、下一序号、各文件字节数/磁盘块数、112 KiB 预算校验 |

`POST /faults` 只有在记录与元数据都确认落盘后才返回 `{"seq": n}`（HTTP 200）；
若重试耗尽仍无法提交，返回 HTTP 500 且存储已收敛回原窗口——原序号未被占用，
值班员重新提交时编号不变。

## 存储设计（`app/logstore.py`）

- 日志从 1 连续编号；逻辑窗口 = 最近 64 条，物理槽位 = 65 个（64 + 1 空闲槽）。
  追加永远写空闲槽，已提交的 64 个槽位写期间不被触碰。
- 提交协议：`pwrite 空闲槽（短写循环写满） → fsync 数据文件 → 写 meta.tmp → fsync → rename 覆盖 meta.dat → fsync 目录`。
  rename 原子，崩溃后只能恢复到追加前或提交后的完整窗口；已确认（rename 完成）的追加不会因重启丢失。
- 每条记录带 magic + 序号 + CRC32；元数据带 CRC，损坏时扫描 65 个槽位重建窗口。
- 磁盘占用封顶：数据文件 65×1056 B = 68640 B + 元数据 14 B + 临时文件 14 B，
  合计 68668 B（按 4 KiB 块取整最坏约 76 KiB），低于 112 KiB 预算；`/stats` 实时校验。

## 2026-12-02 修复：单次 I/O 报错下的追加一致性

### 问题根因（修复前已用单次 EIO 注入复现）

值班员遇到的「网页提示失败、重启后却能续读到那条日志」由两处协议缺口造成，
与任务描述的两个触发点一一对应：

1. **空卷首次录入，替换元数据失败**：首条记录已写入槽 0 并 fsync，
   此时 `os.replace(meta.tmp, meta.dat)` 抛一次 EIO。旧代码直接把异常透传给
   网页返回 500，而 `meta.dat` 从未生成；重启时 `_load_meta` 走
   `_rebuild_from_slots()`，扫描到槽里那条 CRC 合法的**孤儿记录**，把它当成
   已提交，`next_seq` 被重建为 2 —— 提示失败的那条在重启后「复活」。
   实测修复前：`append` 抛 `OSError`，进程内 `next_seq=1`；全新进程重启后
   `next_seq=2`、窗口 `[1,1]`、那条记录可读，`meta.dat` 不存在。
2. **满窗时换完元数据、同步目录报错**：第 65 条写入空闲槽（槽 64）后，
   `os.replace` 已成功把 `meta.dat` 推进到 `next_seq=66`（原子提交点已过），
   随后 `fsync(目录fd)` 抛一次 EIO。旧代码同样返回 500，且内存里
   `self.next_seq` 停在 65；重启读到新元数据，窗口变成 `[2,65]` ——
   原最旧的第 1 条被回绕移出窗口，而「已提示失败」的第 65 条反而在窗口里。
   实测修复前：重启后 `next_seq=66`、窗口 `[2,65]`，序号 1 不可读、序号 65 可读。

### 修复内容（`app/logstore.py`，文件格式与常量不变，旧卷可直接使用）

1. **可恢复报错在原请求内幂等重试**：新增 `_with_retry()`（OSError 指数退避，
   最多 5 次，20ms 起、封顶 200ms）。数据槽写入+数据 fsync、以及整个元数据
   提交单元（重写 `meta.tmp` → fsync → `os.replace` → fsync 目录）都在重试范围内。
   每次重试都按同一 `seq`/同一槽偏移覆盖写数据、用同一内容重写并原子 rename
   元数据，因此单次 I/O 错误被吸收后请求直接成功；**同一请求只写一个槽、
   只推进一次 `next_seq`，不会产生重复记录或跳号**。
2. **最终失败时把磁盘状态收敛回追加前**：重试耗尽仍失败时调用
   `_abort_failed_append(seq, slot)`（锁内、尽力而为、不外抛清理错误，
   原始 OSError 照常上抛 → HTTP 500）：
   - 若新指针已随 rename 生效（读到 `next_seq == seq+1`，对应触发点二），
     用同一原子协议把 `meta.dat` 回滚为旧指针 `seq`；
   - 若 meta 缺失/损坏（空卷首提失败，对应触发点一），补写旧指针 `seq`；
   - 把空闲槽里的孤儿记录整体清零并 fsync 数据文件，使元数据槽位扫描重建
     也不可能把未提交记录提升进窗口；
   - 清理残留 `meta.tmp`。
   收敛后无论本进程继续服务还是全新进程重启，读到的都是追加前原窗口，
   下一次录入仍分配原序号、写同一个空闲槽。
3. **短写处理**：新增 `_pwrite_all()` 循环写满，避免 `pwrite` 短写留下
   半条记录；目录 fd 关闭做了容错。
4. **API 文案**（`app/main.py`）：500 响应改为
   「追加失败，原窗口与编号未变，请重新录入」，明确可安全重提；接口形态不变。
5. **崩溃语义不变**：回滚/清零只在 Python 异常路径执行；进程若在答复前被
   `kill -9`，清理来不及运行，仍由 rename 原子性保证重启只得到「追加前」
   （旧 meta 为准）或「提交后」（新 meta 为准）的完整窗口。

新增测试（不依赖 Docker/FastAPI，仅标准库 + `logstore`）：

- `tests/fault_driver.py`：子进程故障注入驱动，支持
  `replace-once / dirfsync-once / fsync-once / pwrite-once`（单次）与
  `replace-always / dirfsync-always`（持续）故障点，以及 `seed/read/append/stats`
  子命令。故障只存在于注入进程，随后用**全新子进程** `read` 同一目录模拟重启。
- `tests/test_io_faults.py`：6 个测试函数、50 项检查，覆盖空卷/满窗的单次
  I/O 报错重启续读、其余故障点、两类持续故障的失败语义与编号续接、旧卷兼容、
  磁盘预算。

### 实测结果（本次收尾实际运行）

**新增 I/O 故障套件**

```bash
python3 tests/test_io_faults.py     # 系统 Python 3.11 亦可：I/O 故障套件全部通过：50 项检查
/tmp/venv/bin/python tests/test_io_faults.py   # 同上：50 项检查
/tmp/venv/bin/python -m pytest tests/test_io_faults.py -q
# ......                                                                   [100%]
# 6 passed
```

关键实测结论（均为子进程注入 + 全新进程重启）：

| 场景 | 注入 | 结果 |
|---|---|---|
| 空卷首条 | `os.replace` 单次 EIO | 请求内重试成功，`POST` 语义返回 `seq=1`；重启后 `next_seq=2`、窗口 `[1,1]`、内容一致；再录得 `seq=2`，窗口 `[1,2]` |
| 满窗 64 条后第 65 条 | rename 后目录 fsync 单次 EIO | 重试成功 `seq=65`；重启后 `next_seq=66`、窗口 `[2,65]`，2..65 连续无损坏，第 65 条内容正确；重启后续录得 `seq=66`、窗口 `[3,66]` |
| 空卷 | 首次 `os.fsync` / 首次 `os.pwrite` 单次 EIO | 均重试成功 `seq=1`，重启续读内容正确 |
| 满窗 | `os.replace` 单次 EIO | 重试成功 `seq=65`，重启窗口 `[2,65]` 且新条可读 |
| 空卷 | `os.replace` 持续 EIO（不可恢复） | `append` 抛错 → HTTP 500；重启后 `next_seq=1`、窗口 `[1,0]`、0 条（孤儿槽已清零）；重新录入得 `seq=1` 且只有这一条 |
| 满窗 | 目录 fsync 持续 EIO（rename 已生效） | 如实返回 500；重启后 `next_seq=65`、窗口仍为 `[1,64]`，原 64 条逐条不变（最旧第 1 条未丢）；重录得 `seq=65`，提交后窗口正常回绕 `[2,65]`，槽内是重录内容而非失败孤儿 |
| 旧卷 | 10 条无故障卷 | 新代码直接打开，窗口 `[1,10]` 完整，续录 `seq=11` |

磁盘预算（故障套件 `[2]` 实测 `/stats`）：`faults.dat` 恒为 68640 B；
日志+元数据 apparent 合计 68654 B、磁盘块合计 73728 B（= 72 KiB），
均 ≤ 114688 B（112 KiB），`within_budget=true`；磁盘上只有
`faults.dat / meta.dat / meta.tmp` 三类文件，重试与回滚不新增文件。

**旧卷跨版本兼容（额外核对）**：用修复前 HEAD 的 `logstore.py` 在临时目录
构造两类旧卷，再用修复后的 `fault_driver.py`（全新进程）打开：

- 旧代码写入 70 条（已回绕）：新代码读到窗口 `[7,70]`、`missed=[[1,6]]`、
  64 条内容逐条正确；新代码续录得 `seq=71`，窗口正常变为 `[8,71]`。
- 旧代码复现触发点一留下的遗留状态（首条写入成功、replace 失败、无
  `meta.dat`、槽内一条合法孤儿）：新代码经原有槽位重建直接打开为
  `[1,1]`（与旧版重启行为一致，不做激进迁移/删除），续录得 `seq=2`、
  窗口 `[1,2]`。文件格式与常量未变，旧卷可直接使用。

**原端到端套件回归（`tests/test_e2e.py`，8 组场景）**

修复后在本环境多次运行全部通过，检查数随场景 7 并发窗口内确认条数在
106–107 之间（与 README 历史记录的 107 一致），覆盖：连续编号、1 KiB 上限、
64 条窗口/漏号/翻页、非法追加保留窗口、200 条回绕磁盘预算、kill -9 后已确认
不丢、写入中 kill -9 恢复完整窗口、元数据损坏槽位重建。

**网页实跑（等价 Docker CMD，端口 8000，数据目录独立卷）**

- `GET /` → 200（2784 B），页面标题与录入/翻页表单在位；`GET /healthz` → `{"ok":true}`。
- `POST /faults` 录入两条含中文的故障 → `{"seq":1}`、`{"seq":2}`（200）；
  `GET /faults?after=0` 完整读回中文内容；1025 字节合计 → 422；空白设备号 → 422。
- `GET /stats` → `window=[1,2]`、`next_seq=3`、`within_budget=true`。
- 停止进程后用**同一数据目录重启**：`GET /faults` 仍返回 `[1,2]` 两条且内容一致；
  重启后 `POST` 得 `{"seq":3}`，`after=2` 读到第 3 条。
- 端点级故障探针（直接调用 `app.main.add_fault`）：空卷注入单次 replace EIO →
  正常返回 `{"seq":1}`；注入持续 replace EIO → 返回 500 与新错误文案，
  随后 `read_faults` 为空窗口、`store.next_seq=1`，解除故障后重新提交得 `seq=1`。

## 已实测（`tests/test_e2e.py`，8 组场景）

1. 录入与编号：序号从 1 连续分配，内容完整读回，读到末尾返回空页。
2. 1 KiB 上限：1024 字节（含多字节 UTF-8 边界 900+124）可录，1025 被拒；空设备号/空摘要被拒。
3. 覆盖与漏号：写 100 条后窗口 [37,100]，after=0 报漏号 [1,36]，after=10 报 [11,36]，
   after=36 无漏号；每页 10 条可连续翻完整个窗口。
4. 追加失败保留原窗口：超限/空值追加后窗口与记录逐条不变。
5. 磁盘预算：写 200 条充分回绕后，文件合计 68654 B、磁盘块合计 73728 B，均 ≤ 114688 B。
6. 中断恢复（kill -9）：80 条已确认记录重启后逐条可读、内容一致，编号续接 81。
7. 写入进行中 kill -9：已确认记录重启后全部在窗口内、无损坏、序号连续，编号续接。
8. 元数据损坏：毁掉 meta.dat 后从槽位重建，10 条内容完整、编号续接 11。

另做了网页冒烟：`GET /` 200，表单/翻页接口联通；本次修复后又按容器同一命令
实跑并完成跨重启录入/续读（见上节）。

运行测试：

```bash
# 存储 I/O 故障套件（仅需标准库；推荐用装有 app 依赖的解释器）
python3 tests/test_io_faults.py
pytest tests/test_io_faults.py
# 原端到端套件（会自行拉起 uvicorn 子进程，需先 pip install -r app/requirements.txt）
python3 tests/test_e2e.py
```

## 未完成 / 注意事项

- **Docker Compose 未在本沙箱实际跑过**：环境中没有 `docker`/`docker compose`
  二进制、没有 daemon 或 `/var/run/docker.sock`；非特权 user namespace 被禁
  （`unshare -U` 返回 EPERM，关闭沙箱后依旧），无法起 rootless Docker；
  访问 Docker Hub / download.docker.com 超时。已完成的等价验证：compose YAML
  解析通过；按 `app/requirements.txt` 锁定版本在干净 venv 安装成功；用 Dockerfile
  的同一 uvicorn CMD 实跑网页并通过全部录入/续读/重启验证。在具备 Docker 的
  环境执行 `docker compose up --build` 后访问 http://localhost:8000 即可做最终确认。
- `tests/test_e2e.py` 场景 7（并发写入 0.4s 后 kill -9）是固定时间窗的时序断言：
  本共享主机负载较高时偶发 `崩溃前已确认 0 条`（本次在**未修改的 HEAD 原始代码**
  上同样复现，3 次运行中 1 次失败；调度充足时原始代码与修复后代码都能跑出
  106–107 项检查全过）。这是测试本身的时序敏感性，与本次存储修复无关；
  本次未改动原套件语义。新增的 `test_io_faults.py` 全部基于确定性的子进程故障
  注入，不依赖时间窗。
- 未做认证/鉴权，假定部署在网关侧受信网络；如需暴露应加反向代理与访问控制。
- 单进程设计，不能多 worker 运行（进程内锁保证一致性；compose 中已固定
  `--workers 1` 与 `restart: unless-stopped`）。
- 时间戳为服务器本地 Unix 秒，未做时钟回拨防护（序号不依赖时钟，故不影响正确性）。
- 极端情况（整盘坏块、文件系统不保证 rename 原子性、重试期间进程被 kill -9
  且恰好落在回滚中途）超出设计假设；kill -9 路径仍保证重启读到追加前或提交后的
  完整窗口，不会出现半条窗口。
