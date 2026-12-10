"""web/make_manifest.py 单元测试：验证逐分区清单生成、NVS 区间解析及合并/重叠硬拦截。"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent
if str(WEB_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DIR))

import make_manifest  # noqa: E402


def _make_partition_table(entries: list[tuple[int, int, int, int]]) -> bytes:
    buf = bytearray()
    for ptype, subtype, offset, size in entries:
        buf.extend(struct.pack("<HBBII16sI", 0x50AA, ptype, subtype, offset, size, b"part", 0))
    buf.extend(b"\xff" * 32)
    return bytes(buf)


def _make_app_image(version: str) -> bytes:
    buf = bytearray(256)
    buf[0] = 0xE9
    struct.pack_into("<I", buf, make_manifest.APP_DESC_OFFSET, make_manifest.APP_DESC_MAGIC)
    ver_bytes = version.encode("ascii")[:31]
    buf[
        make_manifest.APP_DESC_OFFSET + 16 : make_manifest.APP_DESC_OFFSET + 16 + len(ver_bytes)
    ] = ver_bytes
    return bytes(buf)


class TestMakeManifest(unittest.TestCase):
    def test_parse_nvs_ranges_and_partitions_end(self) -> None:
        table = _make_partition_table(
            [
                (0x01, 0x02, 0x9000, 0x6000),  # NVS
                (0x01, 0x00, 0xF000, 0x2000),  # otadata
                (0x00, 0x10, 0x20000, 0x200000),  # app0
            ]
        )
        self.assertEqual(make_manifest.parse_nvs_ranges(table), [(0x9000, 0xF000)])
        self.assertEqual(make_manifest.partitions_end(table), 0x220000)

    def test_validate_manifest_dict_allows_valid_and_blocks_merged_or_nvs_overlap(self) -> None:
        valid = {
            "name": "BotBod Board",
            "version": "1.2.3",
            "new_install_improv_wait_time": 0,
            "min_flash_bytes": 4 * 1024 * 1024,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0},
                        {"path": "partition-table.bin", "offset": 0x8000},
                        {"path": "botbod.bin", "offset": 0x10000},
                    ],
                }
            ],
        }
        self.assertTrue(make_manifest.validate_manifest_dict(valid))

        # 拦截单个 0x0 合并全片镜像
        merged = {
            **valid,
            "builds": [
                {"chipFamily": "ESP32-S3", "parts": [{"path": "merged.bin", "offset": 0x0}]}
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(merged)

        # 拦截偏移直接落入 NVS [0x9000, 0xf000)
        direct_nvs = {
            **valid,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0},
                        {"path": "partition-table.bin", "offset": 0x8000},
                        {"path": "nvs.bin", "offset": 0x9000},
                        {"path": "botbod.bin", "offset": 0x20000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(direct_nvs)

        # 拦截分片实际尺寸跨越 0x9000
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(
                valid,
                part_sizes={
                    "bootloader.bin": 0xA000,
                    "partition-table.bin": 0x1000,
                    "botbod.bin": 0x1000,
                },
            )

    def test_validate_manifest_dict_supports_dynamic_high_nvs_ranges(self) -> None:
        high_nvs = [(0x20000, 0x26000)]
        unguarded_high = {
            "name": "BotBod Board",
            "version": "1.2.3",
            "new_install_improv_wait_time": 0,
            "min_flash_bytes": 4 * 1024 * 1024,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0},
                        {"path": "partition-table.bin", "offset": 0x8000},
                        {"path": "pre_app.bin", "offset": 0x10000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(unguarded_high, nvs_ranges=high_nvs)

        # 显式传入安全分片尺寸及高地址后续应用分区时应通过
        guarded_high = {
            **unguarded_high,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0},
                        {"path": "partition-table.bin", "offset": 0x8000},
                        {"path": "pre_app.bin", "offset": 0x10000},
                        {"path": "main_app.bin", "offset": 0x26000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(guarded_high, nvs_ranges=high_nvs)

        self.assertTrue(
            make_manifest.validate_manifest_dict(
                guarded_high,
                nvs_ranges=high_nvs,
                part_sizes={
                    "bootloader.bin": 0x4000,
                    "partition-table.bin": 0x1000,
                    "pre_app.bin": 0x10000,
                    "main_app.bin": 0x100000,
                },
            )
        )

        # 传入自定义高地址区间时，默认 [0x9000, 0xf000) 依然受保护（与 JS 端严格一致）
        hit_default_nvs = {
            **unguarded_high,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0, "size": 0x4000},
                        {"path": "partition-table.bin", "offset": 0x8000, "size": 0x1000},
                        {"path": "wipe_default_nvs.bin", "offset": 0x9000, "size": 0x6000},
                        {"path": "main_app.bin", "offset": 0x26000, "size": 0x100000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(hit_default_nvs, nvs_ranges=high_nvs)

    def test_main_generates_partition_safe_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build"
            out = root / "out"
            build.mkdir()

            (build / "bootloader").mkdir()
            (build / "partition_table").mkdir()
            (build / "bootloader" / "bootloader.bin").write_bytes(b"\x00" * 0x4000)
            table = _make_partition_table(
                [
                    (0x01, 0x02, 0x9000, 0x6000),
                    (0x00, 0x00, 0x10000, 0x180000),
                ]
            )
            (build / "partition_table" / "partition-table.bin").write_bytes(table)
            (build / "botbod.bin").write_bytes(_make_app_image("2.0.1+g1234567"))
            (build / "flasher_args.json").write_text(
                json.dumps(
                    {
                        "app": {"file": "botbod.bin"},
                        "partition-table": {"file": "partition_table/partition-table.bin"},
                        "extra_esptool_args": {"chip": "esp32s3"},
                        "flash_files": {
                            "0x0": "bootloader/bootloader.bin",
                            "0x8000": "partition_table/partition-table.bin",
                            "0x10000": "botbod.bin",
                        },
                    }
                ),
                encoding="utf-8",
            )

            orig_argv = sys.argv
            try:
                sys.argv = ["make_manifest.py", str(build), str(out), "BotBod S3"]
                make_manifest.main()
            finally:
                sys.argv = orig_argv

            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "2.0.1+g1234567")
            self.assertEqual(manifest["new_install_improv_wait_time"], 0)
            self.assertEqual(manifest["min_flash_bytes"], 0x190000)
            self.assertEqual(
                manifest["builds"][0]["parts"],
                [
                    {"path": "bootloader.bin", "offset": 0x0, "size": 0x4000},
                    {"path": "partition-table.bin", "offset": 0x8000, "size": len(table)},
                    {"path": "botbod.bin", "offset": 0x10000, "size": 256},
                ],
            )

    def test_main_supports_waveshare_175c_0x10000_layout_and_blocks_overlaps(self) -> None:
        # 基于 BotBod 微雪 1.75C（botbod-waveshare-s3-175c）真实 0x10000 分区表布局构造合成工程
        high_offset_table = _make_partition_table(
            [
                (0x01, 0x02, 0x11000, 0xC000),  # nvs [0x11000, 0x1D000)
                (0x01, 0x00, 0x1D000, 0x2000),  # otadata
                (0x01, 0x01, 0x1F000, 0x1000),  # phy_init
                (0x00, 0x10, 0x20000, 0x400000),  # ota_0
                (0x00, 0x11, 0x420000, 0x400000),  # ota_1
                (0x01, 0x4D, 0xE30000, 0x1D0000),  # bb_queue (总末尾 16 MiB)
            ]
        )
        self.assertEqual(make_manifest.parse_nvs_ranges(high_offset_table), [(0x11000, 0x1D000)])
        self.assertEqual(make_manifest.partitions_end(high_offset_table), 0x1000000)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build_175c"
            out = root / "out_175c"
            (build / "bootloader").mkdir(parents=True)
            (build / "partition_table").mkdir(parents=True)

            boot_bytes = b"\xe9" * 0x5200
            ota_bytes = b"\xff" * 0x2000
            app_bytes = _make_app_image("1.7.5+175c")

            (build / "bootloader" / "bootloader.bin").write_bytes(boot_bytes)
            (build / "partition_table" / "partition-table.bin").write_bytes(high_offset_table)
            (build / "ota_data_initial.bin").write_bytes(ota_bytes)
            (build / "botbod-esp32.bin").write_bytes(app_bytes)
            (build / "flasher_args.json").write_text(
                json.dumps(
                    {
                        "app": {"offset": "0x20000", "file": "botbod-esp32.bin"},
                        "partition-table": {
                            "offset": "0x10000",
                            "file": "partition_table/partition-table.bin",
                        },
                        "extra_esptool_args": {"chip": "esp32s3"},
                        "flash_files": {
                            "0x0": "bootloader/bootloader.bin",
                            "0x10000": "partition_table/partition-table.bin",
                            "0x1d000": "ota_data_initial.bin",
                            "0x20000": "botbod-esp32.bin",
                        },
                    }
                ),
                encoding="utf-8",
            )

            orig_argv = sys.argv
            try:
                sys.argv = ["make_manifest.py", str(build), str(out), "BotBod Waveshare 1.75C"]
                make_manifest.main()
            finally:
                sys.argv = orig_argv

            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "1.7.5+175c")
            self.assertEqual(manifest["new_install_improv_wait_time"], 0)
            self.assertEqual(manifest["min_flash_bytes"], 0x1000000)
            self.assertEqual(manifest["builds"][0]["chipFamily"], "ESP32-S3")
            self.assertEqual(
                manifest["builds"][0]["parts"],
                [
                    {"path": "bootloader.bin", "offset": 0x0, "size": len(boot_bytes)},
                    {
                        "path": "partition-table.bin",
                        "offset": 0x10000,
                        "size": len(high_offset_table),
                    },
                    {"path": "ota_data_initial.bin", "offset": 0x1D000, "size": len(ota_bytes)},
                    {"path": "botbod-esp32.bin", "offset": 0x20000, "size": len(app_bytes)},
                ],
            )
            self.assertTrue(
                make_manifest.validate_manifest_dict(
                    manifest,
                    nvs_ranges=[(0x11000, 0x1D000)],
                    partition_table_offset=0x10000,
                )
            )

            # 越界 1：bootloader 触碰默认 [0x9000, 0xf000) 必须被拦截
            (build / "bootloader" / "bootloader.bin").write_bytes(b"\xe9" * 0x9001)
            with self.assertRaisesRegex(ValueError, "NVS"):
                orig_argv = sys.argv
                try:
                    sys.argv = ["make_manifest.py", str(build), str(out), "BotBod Bad Boot"]
                    make_manifest.main()
                finally:
                    sys.argv = orig_argv

            # 恢复 bootloader，改为 partition-table 膨胀触碰 [0x11000, 0x1D000) 必须被拦截
            (build / "bootloader" / "bootloader.bin").write_bytes(boot_bytes)
            oversize_table = high_offset_table + b"\xff" * (0x1001 - len(high_offset_table))
            (build / "partition_table" / "partition-table.bin").write_bytes(oversize_table)
            with self.assertRaisesRegex(ValueError, "NVS"):
                orig_argv = sys.argv
                try:
                    sys.argv = ["make_manifest.py", str(build), str(out), "BotBod Bad PT"]
                    make_manifest.main()
                finally:
                    sys.argv = orig_argv

    def test_validate_0x10000_partition_table_boundaries_and_merged_rejection(self) -> None:
        # 未提供 size 时，具备 0x10000 分区表及后续应用分片应放行，异常前导分片应拦截
        valid_0x10000_no_size = {
            "name": "Waveshare 1.75C",
            "version": "1.0.0",
            "new_install_improv_wait_time": 0,
            "min_flash_bytes": 16 * 1024 * 1024,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0},
                        {"path": "partition-table.bin", "offset": 0x10000},
                        {"path": "ota_data_initial.bin", "offset": 0x1D000},
                        {"path": "botbod-esp32.bin", "offset": 0x20000},
                    ],
                }
            ],
        }
        self.assertTrue(
            make_manifest.validate_manifest_dict(
                valid_0x10000_no_size,
                nvs_ranges=[(0x11000, 0x1D000)],
                partition_table_offset=0x10000,
            )
        )
        self.assertTrue(
            make_manifest.validate_manifest_dict(
                valid_0x10000_no_size,
                nvs_ranges=[(0x11000, 0x1D000)],
            )
        )

        # 缺失后续分区（仅有 0x0 和 0x10000 无 size）视为疑似越界包拦截
        no_post_part = {
            **valid_0x10000_no_size,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "combined_low.bin", "offset": 0x0},
                        {"path": "app.bin", "offset": 0x10000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(no_post_part)

        # 单 0x0 合并镜像即使携带 size 也必须拦截
        single_merged_with_size = {
            **valid_0x10000_no_size,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [{"path": "merged.bin", "offset": 0x0, "size": 0x4000}],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(
                single_merged_with_size,
                nvs_ranges=[(0x11000, 0x1D000)],
            )

        # 直接落入 [0x11000, 0x1D000) 的分片拦截
        hit_custom_nvs = {
            **valid_0x10000_no_size,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0, "size": 0x5200},
                        {"path": "partition-table.bin", "offset": 0x10000, "size": 0xC00},
                        {"path": "nvs_wipe.bin", "offset": 0x11000, "size": 0x1000},
                        {"path": "botbod-esp32.bin", "offset": 0x20000, "size": 0x100000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(hit_custom_nvs, nvs_ranges=[(0x11000, 0x1D000)])

        # 触碰默认 [0x9000, 0xf000) 依然拦截
        hit_default_nvs = {
            **valid_0x10000_no_size,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0, "size": 0x5200},
                        {"path": "wipe_default.bin", "offset": 0x9000, "size": 0x1000},
                        {"path": "partition-table.bin", "offset": 0x10000, "size": 0xC00},
                        {"path": "botbod-esp32.bin", "offset": 0x20000, "size": 0x100000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "NVS"):
            make_manifest.validate_manifest_dict(hit_default_nvs, nvs_ranges=[(0x11000, 0x1D000)])

    def test_validate_blocks_overlapping_adjacent_non_nvs_parts(self) -> None:
        # 紧贴边界（0x1D000 + 0x3000 == 0x20000）应合法放行
        adjacent_safe = {
            "name": "Waveshare 1.75C",
            "version": "1.0.0",
            "new_install_improv_wait_time": 0,
            "min_flash_bytes": 16 * 1024 * 1024,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0, "size": 0x5200},
                        {"path": "partition-table.bin", "offset": 0x10000, "size": 0xC00},
                        {"path": "ota_data_initial.bin", "offset": 0x1D000, "size": 0x3000},
                        {"path": "botbod-esp32.bin", "offset": 0x20000, "size": 0x100000},
                    ],
                }
            ],
        }
        self.assertTrue(
            make_manifest.validate_manifest_dict(
                adjacent_safe,
                nvs_ranges=[(0x11000, 0x1D000)],
                partition_table_offset=0x10000,
            )
        )

        # otadata (0x1D000, size=0x5000 -> 0x22000) 与 ota_0 (0x20000) 重叠必须拦截
        overlapping_non_nvs = {
            **adjacent_safe,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0, "size": 0x5200},
                        {"path": "partition-table.bin", "offset": 0x10000, "size": 0xC00},
                        {"path": "botbod-esp32.bin", "offset": 0x20000, "size": 0x100000},
                        {"path": "ota_data_initial.bin", "offset": 0x1D000, "size": 0x5000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "重叠"):
            make_manifest.validate_manifest_dict(
                overlapping_non_nvs,
                nvs_ranges=[(0x11000, 0x1D000)],
                partition_table_offset=0x10000,
            )

        # 通过 part_sizes 注入非 NVS 分片重叠尺寸同样必须拦截
        unsized_base = {
            **adjacent_safe,
            "builds": [
                {
                    "chipFamily": "ESP32-S3",
                    "parts": [
                        {"path": "bootloader.bin", "offset": 0x0},
                        {"path": "partition-table.bin", "offset": 0x10000},
                        {"path": "ota_data_initial.bin", "offset": 0x1D000},
                        {"path": "botbod-esp32.bin", "offset": 0x20000},
                    ],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "重叠"):
            make_manifest.validate_manifest_dict(
                unsized_base,
                nvs_ranges=[(0x11000, 0x1D000)],
                part_sizes={
                    "bootloader.bin": 0x5200,
                    "partition-table.bin": 0xC00,
                    "ota_data_initial.bin": 0x3001,
                    "botbod-esp32.bin": 0x100000,
                },
                partition_table_offset=0x10000,
            )

        # 端到端 main() 构造真实重叠文件时应报错中止，且不写出 manifest.json
        high_offset_table = _make_partition_table(
            [
                (0x01, 0x02, 0x11000, 0xC000),
                (0x01, 0x00, 0x1D000, 0x2000),
                (0x00, 0x10, 0x20000, 0x400000),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build_overlap"
            out = root / "out_overlap"
            (build / "bootloader").mkdir(parents=True)
            (build / "partition_table").mkdir(parents=True)
            (build / "bootloader" / "bootloader.bin").write_bytes(b"\xe9" * 0x5200)
            (build / "partition_table" / "partition-table.bin").write_bytes(high_offset_table)
            (build / "ota_data_initial.bin").write_bytes(b"\xff" * 0x5000)
            (build / "botbod-esp32.bin").write_bytes(_make_app_image("1.7.5+overlap"))
            (build / "flasher_args.json").write_text(
                json.dumps(
                    {
                        "app": {"offset": "0x20000", "file": "botbod-esp32.bin"},
                        "partition-table": {
                            "offset": "0x10000",
                            "file": "partition_table/partition-table.bin",
                        },
                        "extra_esptool_args": {"chip": "esp32s3"},
                        "flash_files": {
                            "0x0": "bootloader/bootloader.bin",
                            "0x10000": "partition_table/partition-table.bin",
                            "0x1d000": "ota_data_initial.bin",
                            "0x20000": "botbod-esp32.bin",
                        },
                    }
                ),
                encoding="utf-8",
            )

            orig_argv = sys.argv
            try:
                sys.argv = ["make_manifest.py", str(build), str(out), "BotBod Overlap"]
                with self.assertRaisesRegex(ValueError, "重叠"):
                    make_manifest.main()
            finally:
                sys.argv = orig_argv
            self.assertFalse((out / "manifest.json").exists())

    def test_main_supports_bb_media_extra_part_and_blocks_media_violations(self) -> None:
        # 校验 32 MB 布局新增 0xC20000 16M 只读媒体分区 bb_media（严格避让 [0x11000, 0x1D000) NVS）
        table_32m = _make_partition_table(
            [
                (0x01, 0x02, 0x11000, 0xC000),  # nvs
                (0x01, 0x00, 0x1D000, 0x2000),  # otadata
                (0x01, 0x01, 0x1F000, 0x1000),  # phy_init
                (0x00, 0x10, 0x20000, 0x400000),  # ota_0
                (0x00, 0x11, 0x420000, 0x400000),  # ota_1
                (0x01, 0x82, 0x820000, 0x400000),  # storage
                (0x01, 0x40, 0xC20000, 0x1000000),  # bb_media (16 MiB -> 0x1C20000)
            ]
        )
        self.assertEqual(make_manifest.parse_nvs_ranges(table_32m), [(0x11000, 0x1D000)])
        self.assertEqual(make_manifest.partitions_end(table_32m), 0x1C20000)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build_32m"
            out = root / "out_32m"
            media_bin = root / "bod_capsule_466.bbdv"
            media_bin.write_bytes(b"BBDV01" + b"\x00" * 4090)

            (build / "bootloader").mkdir(parents=True)
            (build / "partition_table").mkdir(parents=True)
            (build / "bootloader" / "bootloader.bin").write_bytes(b"\xe9" * 0x5200)
            (build / "partition_table" / "partition-table.bin").write_bytes(table_32m)
            (build / "ota_data_initial.bin").write_bytes(b"\xff" * 0x2000)
            (build / "botbod-esp32.bin").write_bytes(_make_app_image("0.2.0+bbdv"))
            (build / "flasher_args.json").write_text(
                json.dumps(
                    {
                        "app": {"offset": "0x20000", "file": "botbod-esp32.bin"},
                        "partition-table": {
                            "offset": "0x10000",
                            "file": "partition_table/partition-table.bin",
                        },
                        "extra_esptool_args": {"chip": "esp32s3"},
                        "flash_files": {
                            "0x0": "bootloader/bootloader.bin",
                            "0x10000": "partition_table/partition-table.bin",
                            "0x1d000": "ota_data_initial.bin",
                            "0x20000": "botbod-esp32.bin",
                        },
                    }
                ),
                encoding="utf-8",
            )

            orig_argv = sys.argv
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out),
                    "BotBod Waveshare 1.75C 3D",
                    "--extra-part",
                    f"0xC20000:{media_bin}",
                ]
                make_manifest.main()
            finally:
                sys.argv = orig_argv

            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["min_flash_bytes"], 0x1C20000)
            parts = manifest["builds"][0]["parts"]
            self.assertEqual(len(parts), 5)
            self.assertEqual(
                parts[-1],
                {"path": "bod_capsule_466.bbdv", "offset": 0xC20000, "size": 4096},
            )
            self.assertTrue((out / "bod_capsule_466.bbdv").is_file())

            # 反例 1：附加分片撞击 NVS 区间必须被严格拦截
            out_bad_nvs = root / "out_bad_nvs"
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out_bad_nvs),
                    "BotBod Bad NVS",
                    "--extra-part",
                    f"0x11000:{media_bin}",
                ]
                with self.assertRaisesRegex(ValueError, "NVS"):
                    make_manifest.main()
            finally:
                sys.argv = orig_argv
            self.assertFalse((out_bad_nvs / "manifest.json").exists())

            # 反例 2：附加分片超出分区表上限必须被严格拦截
            out_bad_oob = root / "out_bad_oob"
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out_bad_oob),
                    "BotBod Bad OOB",
                    "--extra-part",
                    f"0x1C1FF00:{media_bin}",
                ]
                with self.assertRaisesRegex(ValueError, "越界"):
                    make_manifest.main()
            finally:
                sys.argv = orig_argv
            self.assertFalse((out_bad_oob / "manifest.json").exists())

            # 反例 3：附加分片与已有基础分片同名覆写必须被严格拦截
            dup_app = root / "botbod-esp32.bin"
            dup_app.write_bytes(b"BBDV01" + b"\x00" * 4090)
            out_bad_dup = root / "out_bad_dup"
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out_bad_dup),
                    "BotBod Bad Dup",
                    "--extra-part",
                    f"0xC20000:{dup_app}",
                ]
                with self.assertRaisesRegex(ValueError, "重名"):
                    make_manifest.main()
            finally:
                sys.argv = orig_argv
            self.assertFalse((out_bad_dup / "manifest.json").exists())

            # 反例 4：附加分片跨越两个不同分区边界（storage 尾 0xC1F800 -> bb_media 头）
            # 必须被严格拦截
            out_bad_cross = root / "out_bad_cross"
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out_bad_cross),
                    "BotBod Bad Cross",
                    "--extra-part",
                    f"0xC1F800:{media_bin}",
                ]
                with self.assertRaisesRegex(ValueError, "边界"):
                    make_manifest.main()
            finally:
                sys.argv = orig_argv
            self.assertFalse((out_bad_cross / "manifest.json").exists())

            # 反例 4b：附加分片落入已有应用程序分区 ota_0 尾部空闲区（0x300000）必须被拦截
            out_bad_app_part = root / "out_bad_app_part"
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out_bad_app_part),
                    "BotBod Bad AppPart",
                    "--extra-part",
                    f"0x300000:{media_bin}",
                ]
                with self.assertRaisesRegex(ValueError, "边界|冲突"):
                    make_manifest.main()
            finally:
                sys.argv = orig_argv
            self.assertFalse((out_bad_app_part / "manifest.json").exists())

            # 反例 4c：带 size 分片覆盖后续无 size 分片同样必须被 validate_manifest_dict 拦截
            mixed_overlap = {
                "name": "BotBod Mixed Overlap",
                "version": "0.2.0",
                "new_install_improv_wait_time": 0,
                "min_flash_bytes": 0x1C20000,
                "builds": [
                    {
                        "chipFamily": "ESP32-S3",
                        "parts": [
                            {"path": "bootloader.bin", "offset": 0x0, "size": 0x5200},
                            {"path": "partition-table.bin", "offset": 0x10000, "size": 0xC00},
                            {"path": "ota_data_initial.bin", "offset": 0x1D000, "size": 0x4000},
                            {"path": "botbod-esp32.bin", "offset": 0x20000},
                        ],
                    }
                ],
            }
            with self.assertRaisesRegex(ValueError, "重叠"):
                make_manifest.validate_manifest_dict(
                    mixed_overlap,
                    nvs_ranges=[(0x11000, 0x1D000)],
                    partition_table_offset=0x10000,
                )

            # 正例 5：不附带 3D 媒体分片时，min_flash_bytes 仍准确反映 32 MB 分区表门槛 0x1C20000
            out_no_media = root / "out_no_media"
            try:
                sys.argv = [
                    "make_manifest.py",
                    str(build),
                    str(out_no_media),
                    "BotBod Waveshare 1.75C Base",
                ]
                make_manifest.main()
            finally:
                sys.argv = orig_argv
            base_manifest = json.loads((out_no_media / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(base_manifest["min_flash_bytes"], 0x1C20000)
            self.assertEqual(len(base_manifest["builds"][0]["parts"]), 4)
            self.assertFalse((out_no_media / "bod_capsule_466.bbdv").exists())


if __name__ == "__main__":
    unittest.main()
