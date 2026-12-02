"""I/O 报错修复的实测套件：单次 I/O 报错下的空卷/满窗重启续读，
以及持续故障（网页提示录入失败）时原窗口保持与编号续接。

设计：
* 所有故障都通过 tests/fault_driver.py 子进程注入，故障进程退出后，
  再用全新子进程 read（= 重启）同一数据目录，验证重启后的续读；
* 不依赖 Docker / FastAPI，只依赖标准库 + app/logstore.py；
  网页与 HTTP 链路仍由 tests/test_e2e.py 覆盖。

用法：
    /tmp/venv/bin/python tests/test_io_faults.py
    或 pytest tests/test_io_faults.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DRIVER = os.path.join(HERE, "fault_driver.py")
BUDGET = 112 * 1024

_passed = 0


def check(cond, msg):
    global _passed
    if not cond:
        raise AssertionError(msg)
    _passed += 1
    print("  ok -", msg)


def run_driver(*args, timeout=120):
    proc = subprocess.run(
        [sys.executable, DRIVER, *args],
        capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise AssertionError(
            f"driver {' '.join(args)} 退出码 {proc.returncode}\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}")
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    if not lines:
        raise AssertionError(f"driver 无 JSON 输出: {' '.join(args)}\n{proc.stderr}")
    return json.loads(lines[-1])


def read_after_restart(d):
    """全新进程打开目录并续读，模拟重启。"""
    return run_driver("read", d)


def test_empty_volume_single_replace_fault():
    """[1] 空卷首条 + 替换元数据单次 EIO：请求内重试成功，重启可续读、编号续接。"""
    print("[1] 空卷：os.replace 单次 I/O 报错（叙事中的触发点一）")
    d = tempfile.mkdtemp(prefix="iof-empty-replace-")
    try:
        r = run_driver("fault-append", d, "replace-once", "SW-E1", "空卷首条故障")
        check(r["ok"] is True, f"单次 replace 报错被请求内重试吸收，返回成功: {r}")
        check(r["seq"] == 1, f"首条序号=1（实际 {r.get('seq')}）")

        p = read_after_restart(d)
        check(p["next_seq"] == 2, f"重启后 next_seq=2（实际 {p['next_seq']}）")
        check(p["window"] == [1, 1], f"重启后窗口=[1,1]（实际 {p['window']}）")
        check([e["seq"] for e in p["entries"]] == [1], "重启后恰好读到第 1 条")
        e = p["entries"][0]
        check(not e["corrupt"], "记录无损坏")
        check(e["device"] == "SW-E1" and e["summary"] == "空卷首条故障",
              "重启后内容与录入一致")

        r = run_driver("append", d, "SW-E2", "第二条故障")
        check(r["ok"] and r["seq"] == 2, f"下一次录入接着编号 2: {r}")
        p = read_after_restart(d)
        check(p["window"] == [1, 2], f"续录后窗口=[1,2]（实际 {p['window']}）")
        check([e["summary"] for e in p["entries"]] == ["空卷首条故障", "第二条故障"],
              "两条记录顺序与内容正确，同一请求只记一条")

        st = run_driver("stats", d)
        check(st["total_disk_bytes"] <= BUDGET,
              f"磁盘块占用 {st['total_disk_bytes']} ≤ {BUDGET}")
        check(set(st["files"]) <= {"faults.dat", "meta.dat", "meta.tmp"},
              "磁盘上只有日志/元数据/临时文件三类文件")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_full_window_single_dirfsync_fault():
    """[2] 满窗 64 条 + 换元数据后目录 fsync 单次 EIO：重试成功，重启窗口正确回绕。"""
    print("[2] 满窗：rename 后目录 fsync 单次 I/O 报错（叙事中的触发点二）")
    d = tempfile.mkdtemp(prefix="iof-full-dirfsync-")
    try:
        r = run_driver("seed", d, "64")
        check(r["ok"] and r["next_seq"] == 65, "预置 64 条，next_seq=65")

        r = run_driver("fault-append", d, "dirfsync-once", "SW-F", "满窗第65条")
        check(r["ok"] is True, f"单次目录 fsync 报错被重试吸收，返回成功: {r}")
        check(r["seq"] == 65, f"第 65 条序号=65（实际 {r.get('seq')}）")

        p = read_after_restart(d)
        check(p["next_seq"] == 66, f"重启后 next_seq=66（实际 {p['next_seq']}）")
        check(p["window"] == [2, 65], f"重启后窗口=[2,65]（实际 {p['window']}）")
        check([e["seq"] for e in p["entries"]] == list(range(2, 66)),
              "重启后窗口内 2..65 连续可读")
        check(not any(e["corrupt"] for e in p["entries"]), "64 条均无损坏")
        check(p["entries"][0]["summary"] == "故障2", "最旧一条为原第 2 条（原第 1 条按回绕移出）")
        last = p["entries"][-1]
        check(last["seq"] == 65 and last["device"] == "SW-F"
              and last["summary"] == "满窗第65条",
              "单次报错的第 65 条确认落盘、重启后可续读")

        r = run_driver("append", d, "SW-F", "第66条")
        check(r["ok"] and r["seq"] == 66, f"重启后续录编号=66（实际 {r}）")
        p = read_after_restart(d)
        check(p["window"] == [3, 66], f"续录后窗口=[3,66]（实际 {p['window']}）")
        check(p["entries"][0]["summary"] == "故障3"
              and p["entries"][-1]["summary"] == "第66条",
              "继续回绕正确：最旧为故障3，最新为第66条")

        st = run_driver("stats", d)
        check(st["files"]["faults.dat"]["bytes"] == 65 * (16 + 1040),
              "数据文件恒为 65×1056=68640 B，不随故障/重试增长")
        check(st["total_bytes"] <= BUDGET and st["total_disk_bytes"] <= BUDGET,
              f"日志+元数据+临时文件合计 ≤ 112 KiB（apparent={st['total_bytes']}, "
              f"blocks={st['total_disk_bytes']}）")
        check(st["within_budget"] is True, "/stats within_budget=true")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_other_single_fault_points():
    """[3] 其余单次故障点（首次 fsync / pwrite / 满窗 replace）同样在请求内恢复。"""
    print("[3] 其他单次 I/O 故障点")
    d = tempfile.mkdtemp(prefix="iof-other-")
    try:
        r = run_driver("fault-append", d, "fsync-once", "SW-A", "首次fsync报错")
        check(r["ok"] and r["seq"] == 1, f"首次 fsync 单次报错可恢复: {r}")
        p = read_after_restart(d)
        check(p["window"] == [1, 1] and p["entries"][0]["summary"] == "首次fsync报错",
              "fsync 故障后重启续读正确")

        d2 = tempfile.mkdtemp(prefix="iof-pwrite-")
        try:
            r = run_driver("fault-append", d2, "pwrite-once", "SW-P", "pwrite报错")
            check(r["ok"] and r["seq"] == 1, f"pwrite 单次报错可恢复: {r}")
            p = read_after_restart(d2)
            check(p["entries"][0]["summary"] == "pwrite报错", "pwrite 故障后内容正确")
        finally:
            shutil.rmtree(d2, ignore_errors=True)

        d3 = tempfile.mkdtemp(prefix="iof-full-replace-")
        try:
            run_driver("seed", d3, "64")
            r = run_driver("fault-append", d3, "replace-once", "SW-R", "满窗replace报错")
            check(r["ok"] and r["seq"] == 65, f"满窗 replace 单次报错可恢复: {r}")
            p = read_after_restart(d3)
            check(p["window"] == [2, 65]
                  and p["entries"][-1]["summary"] == "满窗replace报错",
                  "满窗 replace 故障后重启窗口=[2,65] 且新条可读")
        finally:
            shutil.rmtree(d3, ignore_errors=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_persistent_empty_failure_preserves_window():
    """[4] 空卷持续 replace 故障 => 网页提示失败；重启前后都是空窗口，编号仍从 1 开始。"""
    print("[4] 空卷：持续故障导致录入失败（验证'已提示失败'语义）")
    d = tempfile.mkdtemp(prefix="iof-term-empty-")
    try:
        r = run_driver("fault-append", d, "replace-always", "SW-X", "注定失败的一条")
        check(r["ok"] is False and "OSError" in r["error"]
              and "replace" in r["error"],
              f"持续故障时 append 失败并上抛（网页将返回 500）: {r}")

        p = read_after_restart(d)
        check(p["next_seq"] == 1, f"失败后重启 next_seq 仍=1（实际 {p['next_seq']}）")
        check(p["window"] == [1, 0] and p["entries"] == [],
              f"重启后读到原空窗口（实际 window={p['window']}, "
              f"entries={len(p['entries'])}）——孤儿记录未被重建提升")

        r = run_driver("append", d, "SW-Y", "值班员重新录入")
        check(r["ok"] and r["seq"] == 1, f"下一次录入接着原编号 1: {r}")
        p = read_after_restart(d)
        check(p["window"] == [1, 1] and p["entries"][0]["summary"] == "值班员重新录入",
              "重录成功且为序号 1，失败请求没有留下重复/幻影记录")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_persistent_full_dirfsync_failure_preserves_window():
    """[5] 满窗 rename 成功但目录 fsync 持续失败 => 报失败；重启仍为原 [1,64]，
    最旧一条不丢，下一次录入仍取 65（修复前此场景重启会少掉最旧一条）。"""
    print("[5] 满窗：目录 fsync 持续失败（叙事触发点二的不可恢复版本）")
    d = tempfile.mkdtemp(prefix="iof-term-full-")
    try:
        run_driver("seed", d, "64")
        r = run_driver("fault-append", d, "dirfsync-always", "SW-X", "失败的第65条")
        check(r["ok"] is False and "OSError" in r["error"]
              and "fsync" in r["error"],
              f"提交确认耗尽后如实返回失败: {r}")

        p = read_after_restart(d)
        check(p["next_seq"] == 65, f"重启后 next_seq 仍=65（实际 {p['next_seq']}）")
        check(p["window"] == [1, 64], f"重启后仍是原窗口 [1,64]（实际 {p['window']}）")
        check([e["seq"] for e in p["entries"]] == list(range(1, 65)),
              "原窗口 1..64 一条不少")
        check(all(e["summary"] == f"故障{i}" for i, e in enumerate(p["entries"], start=1)),
              "原 64 条内容逐条不变（最旧的第 1 条没有因误提交而被挤出）")
        check(all(not e["corrupt"] for e in p["entries"]), "原窗口无损坏")

        r = run_driver("append", d, "SW-Y", "重启后重录第65条")
        check(r["ok"] and r["seq"] == 65, f"下一次录入接着原编号 65: {r}")
        p = read_after_restart(d)
        check(p["window"] == [2, 65], "重录提交后窗口正常回绕为 [2,65]")
        check(p["entries"][-1]["summary"] == "重启后重录第65条"
              and p["entries"][-1]["device"] == "SW-Y",
              "序号 65 位置是重录的新内容，而非失败请求的孤儿内容")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_old_volume_compatible():
    """[6] 旧格式卷（本修复前后文件格式不变）可直接打开续读。"""
    print("[6] 旧卷直接使用：无故障录入 10 条后，新代码重启续读与续录")
    d = tempfile.mkdtemp(prefix="iof-oldvol-")
    try:
        r = run_driver("seed", d, "10", "旧故障")
        check(r["ok"] and r["next_seq"] == 11, "旧卷预置 10 条")
        p = read_after_restart(d)
        check(p["window"] == [1, 10]
              and [e["summary"] for e in p["entries"]] == [f"旧故障{i}" for i in range(1, 11)],
              "旧卷 10 条完整可读")
        r = run_driver("append", d, "SW-OLD", "旧卷续录")
        check(r["ok"] and r["seq"] == 11, "旧卷编号续接 11")
    finally:
        shutil.rmtree(d, ignore_errors=True)


ALL_TESTS = [
    test_empty_volume_single_replace_fault,
    test_full_window_single_dirfsync_fault,
    test_other_single_fault_points,
    test_persistent_empty_failure_preserves_window,
    test_persistent_full_dirfsync_failure_preserves_window,
    test_old_volume_compatible,
]


def main():
    for fn in ALL_TESTS:
        fn()
    print(f"\nI/O 故障套件全部通过：{_passed} 项检查")


if __name__ == "__main__":
    main()
