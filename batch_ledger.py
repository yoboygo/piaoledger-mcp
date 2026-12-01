#!/usr/bin/env python3
"""
票小账 —— 批量台账实战脚本（分片 + 增量落盘 + 断点续跑）
=========================================================
用法:
    python batch_ledger.py <票据目录> <台账.csv> [--chunk 10] [--no-recursive]

示例:
    python batch_ledger.py ~/票据/2026Q4 ~/台账_2026Q4.csv --chunk 10

特性:
    - 分片调用，每片 N 个文件（默认 10，约 20s），不会撞客户端超时
    - 每张票处理完立即写一行并 fsync，Ctrl-C 中断也不丢已完成部分
    - 重跑同一条命令自动跳过已落盘文件，从断点继续
    - 结束打印汇总：成功 / 失败 / 续跑跳过 / 耗时 / 失败清单
"""

import argparse
import os
import sys
import time

from tools import batch_extract_folder


def main() -> int:
    ap = argparse.ArgumentParser(description="批量票据 → 台账 CSV（分片 + 增量落盘）")
    ap.add_argument("folder", help="票据目录（支持 PDF / PNG / JPG / WEBP / HEIC ...）")
    ap.add_argument("ledger", help="输出台账 CSV 路径；已存在则续跑")
    ap.add_argument("--chunk", type=int, default=10, help="每片文件数（默认 10）")
    ap.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    args = ap.parse_args()

    if not os.path.isdir(args.folder):
        print(f"❌ 目录不存在: {args.folder}", file=sys.stderr)
        return 1
    if args.chunk <= 0:
        print("❌ --chunk 必须大于 0", file=sys.stderr)
        return 1

    offset = 0
    chunk_no = 0
    n_success = n_failed = n_resumed = 0
    failures = []
    total = None
    t0 = time.time()

    print(f"📂 目录: {args.folder}")
    print(f"📄 台账: {args.ledger}")
    print(f"🔪 分片: 每片 {args.chunk} 个\n")

    while True:
        chunk_no += 1
        page = batch_extract_folder(
            args.folder,
            recursive=not args.no_recursive,
            limit=args.chunk,
            offset=offset,
            ledger_path=args.ledger,
            resume=True,
            progress=False,
        )

        if "_error" in page:
            print(f"❌ {page['_error']}", file=sys.stderr)
            return 1

        if total is None:
            total = page["n_total_found"]
            if page["scanned_files"] != total:
                print(
                    f"🧹 去重: 扫描 {page['scanned_files']} → 唯一 {total}"
                    f"（跳过衍生 {page['skipped_derived']} / 重复 {page['skipped_duplicate']}）\n"
                )

        n_success += page["n_success"]
        n_failed += page["n_failed"]
        n_resumed += page["n_skipped_resume"]
        failures.extend(page["failures"])

        print(
            f"  第 {chunk_no} 片 (offset={page['offset']}): "
            f"成功 {page['n_success']} / 失败 {page['n_failed']} / "
            f"续跑跳过 {page['n_skipped_resume']}   [{page['total_elapsed_s']}s]"
        )

        if not page["has_more"]:
            break
        offset = page["next_offset"]

    elapsed = time.time() - t0
    print("\n" + "=" * 56)
    print(f"✅ 完成: 共 {total} 个文件")
    print(f"   本次成功 {n_success} / 失败 {n_failed} / 续跑跳过 {n_resumed}")
    print(f"   耗时 {elapsed:.1f}s")
    print(f"   台账 {args.ledger}")

    if failures:
        print(f"\n⚠️ {len(failures)} 个文件失败（已写入台账，状态=失败）:")
        for f in failures[:10]:
            print(f"   - {f['file']}: {f['_error'][:80]}")
        if len(failures) > 10:
            print(f"   ... 其余 {len(failures) - 10} 个见台账")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # 每张票已 fsync 落盘，中断不丢数据；重跑同一命令即可续上
        print("\n\n⏸  已中断 —— 已完成的票据都已写入台账，重跑同一命令即可从断点继续。", file=sys.stderr)
        sys.exit(130)
