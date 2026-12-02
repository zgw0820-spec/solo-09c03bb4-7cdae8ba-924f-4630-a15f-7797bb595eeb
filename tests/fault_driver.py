"""单次 I/O 报错注入驱动（由 tests/test_io_faults.py 以子进程启动）。

用子进程而不是同进程 monkeypatch，是为了让"重启"成为真正的新进程：
故障只存在于 fault-append 这一次调用的进程里，随后 read/append/stats
都是全新进程打开同一数据目录，等价于值班场景的"重启后续读"。

用法：
  python fault_driver.py seed <dir> <n> [summary_prefix]
  python fault_driver.py fault-append <dir> <point> <device> <summary>
  python fault_driver.py read <dir>
  python fault_driver.py append <dir> <device> <summary>
  python fault_driver.py stats <dir>

<point> 取值：
  replace-once     os.replace 第一次调用抛 EIO（模拟空卷替换元数据单次失败）
  dirfsync-once    第一次对目录 fd 的 os.fsync 抛 EIO（模拟满窗换元数据后同步目录报错）
  fsync-once       第一次 os.fsync 调用抛 EIO（最先命中数据文件落盘步）
  pwrite-once      第一次 os.pwrite 调用抛 EIO
  replace-always   os.replace 始终抛 EIO（不可恢复，用于验证失败语义与回滚）
  dirfsync-always  对目录 fd 的 os.fsync 始终抛 EIO
"""

import json
import os
import stat
import sys
import errno

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "..", "app"))
sys.path.insert(0, APP_DIR)

from logstore import LogStore, WINDOW, _DISK_BUDGET  # noqa: E402


def _json(obj):
    print(json.dumps(obj, ensure_ascii=False))


def install_fault(point):
    """在 os 模块上安装一次性/持续的 I/O 故障包装。"""
    real_replace = os.replace
    real_fsync = os.fsync
    real_pwrite = os.pwrite

    if point == "replace-once":
        fired = {"v": False}

        def wrapped_replace(src, dst):
            if not fired["v"]:
                fired["v"] = True
                raise OSError(errno.EIO, "injected single I/O error on os.replace")
            return real_replace(src, dst)

        os.replace = wrapped_replace

    elif point == "replace-always":
        def wrapped_replace(src, dst):
            raise OSError(errno.EIO, "injected persistent I/O error on os.replace")

        os.replace = wrapped_replace

    elif point in ("dirfsync-once", "dirfsync-always"):
        once = (point == "dirfsync-once")
        fired = {"v": False}

        def wrapped_fsync(fd):
            try:
                is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
            except OSError:
                is_dir = False
            if is_dir and (not once or not fired["v"]):
                fired["v"] = True
                raise OSError(errno.EIO,
                              f"injected I/O error on directory fsync ({point})")
            return real_fsync(fd)

        os.fsync = wrapped_fsync

    elif point == "fsync-once":
        fired = {"v": False}

        def wrapped_fsync(fd):
            if not fired["v"]:
                fired["v"] = True
                raise OSError(errno.EIO, "injected single I/O error on first os.fsync")
            return real_fsync(fd)

        os.fsync = wrapped_fsync

    elif point == "pwrite-once":
        fired = {"v": False}

        def wrapped_pwrite(fd, data, offset):
            if not fired["v"]:
                fired["v"] = True
                raise OSError(errno.EIO, "injected single I/O error on os.pwrite")
            return real_pwrite(fd, data, offset)

        os.pwrite = wrapped_pwrite

    else:
        raise SystemExit(f"unknown fault point: {point}")


def cmd_seed(d, n, prefix="故障"):
    store = LogStore(d)
    try:
        for i in range(1, int(n) + 1):
            store.append(f"SW-SEED-{i % 7}", f"{prefix}{i}")
        _json({"ok": True, "seeded": int(n), "next_seq": store.next_seq})
    finally:
        store.close()


def cmd_fault_append(d, point, device, summary):
    store = LogStore(d)
    try:
        install_fault(point)
        seq = store.append(device, summary)
        _json({"ok": True, "seq": seq, "next_seq": store.next_seq})
    except OSError as e:
        _json({"ok": False, "error": f"{type(e).__name__}: {e}"})
    finally:
        store.close()


def cmd_append(d, device, summary):
    store = LogStore(d)
    try:
        seq = store.append(device, summary)
        _json({"ok": True, "seq": seq, "next_seq": store.next_seq})
    except OSError as e:
        _json({"ok": False, "error": f"{type(e).__name__}: {e}"})
    finally:
        store.close()


def cmd_read(d):
    store = LogStore(d)
    try:
        page = store.read_page(0, WINDOW)
        _json({
            "ok": True,
            "next_seq": store.next_seq,
            "window": page["window"],
            "missed": page["missed"],
            "entries": [
                {
                    "seq": e["seq"],
                    "device": e.get("device"),
                    "summary": e.get("summary"),
                    "corrupt": bool(e.get("corrupt")),
                }
                for e in page["entries"]
            ],
        })
    finally:
        store.close()


def cmd_stats(d):
    store = LogStore(d)
    try:
        st = store.stats()
        st["budget"] = _DISK_BUDGET
        _json(st)
    finally:
        store.close()


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    cmd = argv[1]
    if cmd == "seed":
        cmd_seed(argv[2], argv[3], argv[4] if len(argv) > 4 else "故障")
    elif cmd == "fault-append":
        cmd_fault_append(argv[2], argv[3], argv[4], argv[5])
    elif cmd == "append":
        cmd_append(argv[2], argv[3], argv[4])
    elif cmd == "read":
        cmd_read(argv[2])
    elif cmd == "stats":
        cmd_stats(argv[2])
    else:
        raise SystemExit(f"unknown command: {cmd}")


if __name__ == "__main__":
    main(sys.argv)
