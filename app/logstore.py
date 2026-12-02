"""崩溃安全的定长槽位环形日志存储（单进程）。

设计要点
--------
* 逻辑窗口 = 最近 64 条已提交记录；物理槽位 = 65 个（窗口 64 + 1 个空闲槽）。
  追加永远写入当前空闲槽，已提交的 64 个槽位在写期间绝不被触碰，
  因此"追加失败/中途掉电保留原窗口"。
* 槽位映射 slot(seq) = (seq - 1) % 65。任意 64 个连续序号占满 64 个不同槽位，
  唯一空闲的槽位恰好是 slot(next_seq)，即下一次追加的目标。
* 每条记录带 magic + 序号 + CRC32，读时校验；元数据也带 CRC，
  元数据损坏时退回扫描全部槽位重建窗口。

提交协议（顺序不能变）
----------------------
1. pwrite 新记录到空闲槽（短写循环写满）；
2. fsync 数据文件；
3. 写 meta.tmp -> fsync -> rename 覆盖 meta.dat -> fsync 目录。
rename 是原子的提交点，所以进程在答复前被 kill -9 时，重启后元数据
要么是追加前版本、要么是提交后版本，恢复出来的窗口必然是二者之一的
完整窗口。

I/O 报错处理（本次修复）
------------------------
值班员看到"录入失败"后重启却能续读到那条日志，根因是两类单次 I/O 错误
穿过了提交协议：

* 空卷首条：记录已写入并 fsync 到槽 0，但 ``os.replace(meta.tmp, meta.dat)``
  报 EIO，meta.dat 不存在；旧代码直接把异常抛给网页报 500，而重启时
  ``_rebuild_from_slots`` 扫描到槽里那条有效孤儿记录，把它当成已提交，
  next_seq 被重建为 2 —— 失败的那条"复活"。
* 满窗追加第 65 条：rename 已成功（meta.dat 已是 next=66），随后
  fsync 目录报 EIO；旧代码同样报 500 且内存 next_seq 停在 65。重启读到
  新元数据，窗口变成 [2,65]，最旧的第 1 条因回绕被移出窗口 ——
  即"报了失败，重启却少掉最旧一条、多出失败那条"。

修复策略：

* 步骤 1-3 的每次 I/O 都包在幂等重试里（指数退避，默认 5 次）。
  一次注入的/瞬时的 EIO 在原请求内即被吸收：提交单元每次重试都从头
  重写 meta.tmp 再原子 rename 同一内容，数据槽也按同一 seq/偏移覆盖写，
  所以同一请求只产生一条记录，确认全部落盘后才返回成功序号。
* 若重试耗尽、追加最终仍无法确认提交（网页据此提示失败），
  ``_abort_failed_append`` 在锁内尽力把磁盘状态收敛回追加前：
  - 新指针若已随 rename 生效（cur == seq+1），用同一原子协议把
    meta.dat 回滚为旧指针 seq；
  - meta 缺失/损坏（空卷首提失败）则补写旧指针 seq；
  - 把空闲槽里的孤儿记录整体清零并 fsync，使槽位扫描重建也不可能
    把未提交记录提升进窗口；
  - 清理残留 meta.tmp。
  之后原始 OSError 照常上抛 -> HTTP 500。于是无论进程是否重启，
  读到的都是追加前的原窗口，下一次录入仍分配原序号、写同一个空闲槽。
* 清理只发生在 Python 异常路径；kill -9 时来不及执行，仍由 rename
  原子性保证重启只得到追加前或提交后的完整窗口。

磁盘占用（apparent / 按 4KiB 块取整）
  faults.dat  65 * (16 + 1040) = 68640 B  -> 69632 B
  meta.dat    14 B                        ->  4096 B
  meta.tmp    14 B（仅提交瞬间存在）        ->  4096 B
  合计约 67 KiB（块取整后约 76 KiB），低于 112 KiB 预算。
重试与回滚不新增任何文件，占用上限不变。
"""

import errno
import os
import struct
import threading
import time
import zlib

WINDOW = 64                 # 对外开放续读的最近条数
SLOTS = WINDOW + 1          # 物理槽位数（多 1 个空闲槽用于崩溃安全追加）
MAX_FIELD_BYTES = 1024      # 设备号 + 故障摘要合计上限（1 KiB）

_HEADER = struct.Struct("<H Q H I")   # magic, seq, payload_len, crc32
_MAGIC = 0x4653                       # 'FS'
_PAYLOAD_CAP = 1040                   # ts(8) + dev_len(2) + 1024 = 1034，取整
SLOT_SIZE = _HEADER.size + _PAYLOAD_CAP
DATA_FILE = "faults.dat"

_META_BODY = struct.Struct("<H Q")    # magic, next_seq
_META_MAGIC = 0x4D54                  # 'MT'
META_FILE = "meta.dat"
META_TMP = "meta.tmp"

_DISK_BUDGET = 112 * 1024             # 日志+元数据+临时文件合计上限

# 瞬时 I/O 错误（含故障注入的单次 EIO）在原请求内的重试参数
_IO_ATTEMPTS = 5
_IO_BASE_DELAY = 0.02                 # 首次退避 20ms，之后翻倍，封顶 200ms
_IO_MAX_DELAY = 0.2


def _with_retry(op, attempts=_IO_ATTEMPTS, base_delay=_IO_BASE_DELAY):
    """执行幂等 I/O 操作，遇 OSError 指数退避重试；耗尽则抛出最后一个错误。"""
    delay = base_delay
    last_err = None
    for i in range(attempts):
        try:
            return op()
        except OSError as e:
            last_err = e
            if i == attempts - 1:
                break
            time.sleep(delay)
            delay = min(delay * 2, _IO_MAX_DELAY)
    raise last_err


def _pwrite_all(fd, data, offset):
    """pwrite 可能短写，循环直到 data 全部写到 offset 起的位置。"""
    view = memoryview(data)
    total = len(view)
    written = 0
    while written < total:
        n = os.pwrite(fd, view[written:], offset + written)
        if not n or n < 0:
            raise OSError(errno.EIO, "pwrite 无进展（短写）")
        written += n


class LogStore:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        self._lock = threading.Lock()
        self._data_path = os.path.join(self.dir, DATA_FILE)
        self._meta_path = os.path.join(self.dir, META_FILE)
        self._tmp_path = os.path.join(self.dir, META_TMP)
        # 清理上次提交中途可能残留的临时文件
        try:
            os.unlink(self._tmp_path)
        except FileNotFoundError:
            pass
        new_file = not os.path.exists(self._data_path)
        self._fd = os.open(self._data_path, os.O_RDWR | os.O_CREAT, 0o600)
        if new_file:
            os.ftruncate(self._fd, SLOTS * SLOT_SIZE)
        self.next_seq = self._load_meta()

    # ---------- 元数据 ----------

    def _read_meta_next(self):
        """读取并校验 meta.dat 的 next_seq；文件缺失/损坏/非法时返回 None。"""
        try:
            with open(self._meta_path, "rb") as f:
                blob = f.read()
        except OSError:
            return None
        try:
            body, crc = blob[:-4], blob[-4:]
            if len(body) != _META_BODY.size:
                return None
            (stored_crc,) = struct.unpack("<I", crc)
            if zlib.crc32(body) != stored_crc:
                return None
            magic, nxt = _META_BODY.unpack(body)
        except (struct.error, zlib.error):
            return None
        if magic != _META_MAGIC or nxt < 1:
            return None
        return nxt

    def _load_meta(self):
        nxt = self._read_meta_next()
        if nxt is not None:
            return nxt
        return self._rebuild_from_slots()

    def _rebuild_from_slots(self):
        """元数据缺失/损坏时的兜底：扫描槽位，取完整连续窗口的最大末尾序号。"""
        valid = set()
        for k in range(SLOTS):
            hdr = os.pread(self._fd, _HEADER.size, k * SLOT_SIZE)
            if len(hdr) < _HEADER.size:
                continue
            magic, seq, plen, crc = _HEADER.unpack(hdr)
            if magic != _MAGIC or plen > _PAYLOAD_CAP or (seq - 1) % SLOTS != k:
                continue
            payload = os.pread(self._fd, plen, k * SLOT_SIZE + _HEADER.size)
            if len(payload) == plen and zlib.crc32(payload) == crc:
                valid.add(seq)
        hi = 0
        for s in sorted(valid, reverse=True):
            lo = max(1, s - WINDOW + 1)
            if all(x in valid for x in range(lo, s + 1)):
                hi = s
                break
        return hi + 1

    def _meta_blob(self, next_seq):
        body = _META_BODY.pack(_META_MAGIC, next_seq)
        return body + struct.pack("<I", zlib.crc32(body))

    def _commit_meta(self, next_seq):
        """原子提交元数据指针 next_seq。

        整个"写 tmp -> fsync -> rename -> fsync 目录"单元幂等：
        每次尝试都重写同一个 meta.tmp 并以同一内容 rename，
        因此遇到单次 I/O 错误重试不会留下多份元数据或跳号。
        """
        blob = self._meta_blob(next_seq)
        tmp = self._tmp_path
        meta = self._meta_path

        def _commit_once():
            with open(tmp, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, meta)   # 原子提交点
            dirfd = os.open(self.dir, os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                try:
                    os.close(dirfd)
                except OSError:
                    pass

        _with_retry(_commit_once)

    def _abort_failed_append(self, seq, slot):
        """追加最终失败后的收敛（尽力而为，绝不外抛）。

        目标：让"已提示失败"的这次录入在本进程和重启后都不进入窗口，
        下一次录入继续使用原序号 seq。
        """
        try:
            cur = self._read_meta_next()
            if cur != seq:
                # cur == seq+1：rename 已生效但后续确认耗尽 -> 回滚指针；
                # cur is None：meta 缺失/损坏（空卷首提失败）-> 补写旧指针。
                # cur 为其他异常值时也以追加前指针为准收敛。
                try:
                    self._commit_meta(seq)
                except OSError:
                    pass
            # 清零空闲槽中的孤儿记录（含头部与载荷），使元数据重建
            # 也不会把这条未提交记录扫描成已提交。
            try:
                _pwrite_all(self._fd, b"\x00" * SLOT_SIZE, slot * SLOT_SIZE)
                os.fsync(self._fd)
            except OSError:
                pass
            try:
                os.unlink(self._tmp_path)
            except OSError:
                pass
        except Exception:
            # 清理失败不应掩盖导致追加失败的原始 OSError
            pass

    # ---------- 追加 ----------

    def append(self, device, summary):
        """追加一条记录，返回分配的序号。

        成功（记录与元数据均确认落盘）才返回序号；最终失败抛 OSError/ValueError，
        且磁盘状态已收敛回追加前窗口，原序号未被占用。
        一次调用只写一个槽、只推进一次 next_seq。
        """
        dev_b = device.encode("utf-8")
        sum_b = summary.encode("utf-8")
        if len(dev_b) + len(sum_b) > MAX_FIELD_BYTES:
            raise ValueError("设备号+故障摘要合计超过 1 KiB")
        payload = struct.pack("<q H", int(time.time()), len(dev_b)) + dev_b + sum_b
        with self._lock:
            seq = self.next_seq
            rec = _HEADER.pack(_MAGIC, seq, len(payload), zlib.crc32(payload))
            slot = (seq - 1) % SLOTS
            record = rec + payload

            def _write_record_once():
                # 1. 写空闲槽（已提交的 64 个槽位不受影响）；同偏移覆盖写，
                #    重试安全，不会产生第二条记录。
                _pwrite_all(self._fd, record, slot * SLOT_SIZE)
                # 2. 数据落盘
                os.fsync(self._fd)

            try:
                _with_retry(_write_record_once)
                # 3. 原子提交元数据（内部对单次 I/O 错误在本请求内重试）
                self._commit_meta(seq + 1)
            except OSError:
                self._abort_failed_append(seq, slot)
                raise
            self.next_seq = seq + 1
            return seq

    # ---------- 读取 ----------

    def _read_slot(self, seq):
        off = ((seq - 1) % SLOTS) * SLOT_SIZE
        hdr = os.pread(self._fd, _HEADER.size, off)
        if len(hdr) < _HEADER.size:
            return {"seq": seq, "corrupt": True}
        magic, s, plen, crc = _HEADER.unpack(hdr)
        if magic != _MAGIC or s != seq or plen > _PAYLOAD_CAP:
            return {"seq": seq, "corrupt": True}
        payload = os.pread(self._fd, plen, off + _HEADER.size)
        if len(payload) != plen or zlib.crc32(payload) != crc:
            return {"seq": seq, "corrupt": True}
        try:
            ts, dlen = struct.unpack("<q H", payload[:10])
            device = payload[10:10 + dlen].decode("utf-8")
            summary = payload[10 + dlen:].decode("utf-8")
        except (struct.error, UnicodeDecodeError):
            return {"seq": seq, "corrupt": True}
        return {"seq": seq, "ts": ts, "device": device, "summary": summary}

    def read_page(self, after, limit):
        """按同一窗口返回一页：after 之后最多 limit 条 + 因覆盖漏掉的区间。"""
        limit = max(1, min(WINDOW, limit))
        after = max(0, after)
        with self._lock:
            hi = self.next_seq - 1
            lo = max(1, hi - WINDOW + 1)
            missed = []
            start = after + 1
            if start < lo:
                missed.append([start, lo - 1])   # 这些序号已被覆盖，无法补读
                start = lo
            entries = []
            end = min(hi, start + limit - 1)
            for seq in range(start, end + 1):
                entries.append(self._read_slot(seq))
            next_after = entries[-1]["seq"] if entries else after
            return {
                "window": [lo, hi],       # 本页所依据的窗口
                "missed": missed,         # 因覆盖漏掉的序号区间
                "entries": entries,
                "next_after": next_after, # 翻下一页时填入的 after
            }

    # ---------- 统计 ----------

    def stats(self):
        files = {}
        total_apparent = 0
        total_blocks = 0
        for name in (DATA_FILE, META_FILE, META_TMP):
            p = os.path.join(self.dir, name)
            try:
                st = os.stat(p)
            except FileNotFoundError:
                continue
            files[name] = {"bytes": st.st_size, "disk_bytes": st.st_blocks * 512}
            total_apparent += st.st_size
            total_blocks += st.st_blocks * 512
        with self._lock:
            hi = self.next_seq - 1
            lo = max(1, hi - WINDOW + 1)
        return {
            "window": [lo, hi],
            "next_seq": self.next_seq,
            "files": files,
            "total_bytes": total_apparent,
            "total_disk_bytes": total_blocks,
            "disk_budget_bytes": _DISK_BUDGET,
            "within_budget": total_blocks <= _DISK_BUDGET,
        }

    def close(self):
        os.close(self._fd)
