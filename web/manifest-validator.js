// BotBod 烧录清单校验模块（独立纯逻辑，零外部依赖）
//
// 强制校验 ESP Web Tools 清单必须使用多分区真实偏移烧录：
// 1. 拒绝非对象、空 builds、缺少 parts、new_install_improv_wait_time !== 0、非正整数 min_flash_bytes；
// 2. 硬拦截单个 0x0 合并全片镜像（会以 0xFF 覆盖 NVS 分区导致配对与无线配置丢失）；
// 3. 硬拦截与保护区间 [0x9000, 0xf000) 重叠的分片（包括偏移落入、尺寸交集或未限界的跨越前导分片）。

import { LocalizedError } from "./i18n.js";

export const NVS_RANGE_START = 0x9000;
export const NVS_RANGE_END = 0xf000;
const PARTITION_TABLE_OFFSET = 0x8000;
const PARTITION_TABLE_OFFSET_ALT = 0x10000;
const MAX_BOOTLOADER_OFFSET = 0x1000;

function failInvalid(reason) {
  throw new LocalizedError("manifest.invalid", { reason });
}

function failNvs() {
  throw new LocalizedError("manifest.nvsProtected");
}

function intervalsOverlap(startA, endA, startB, endB) {
  return startA < endB && endA > startB;
}

// 规范化单个 NVS 保护区间（兼容 { start, end } 对象与 [start, end] 二元数组）。
function parseNvsRangeEntry(entry) {
  if (Array.isArray(entry)) {
    if (entry.length !== 2) return null;
    const [start, end] = entry;
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || start >= end) {
      return null;
    }
    return { start, end };
  }
  if (entry && typeof entry === "object") {
    const { start, end } = entry;
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || start >= end) {
      return null;
    }
    return { start, end };
  }
  return null;
}

// 规范化受保护 NVS 区间列表，始终包含默认区间 [0x9000, 0xf000) 并与自定义区间合并去重。
function normalizeNvsRanges(nvsRanges) {
  const ranges = [{ start: NVS_RANGE_START, end: NVS_RANGE_END }];
  if (!Array.isArray(nvsRanges)) return ranges;
  for (const raw of nvsRanges) {
    const parsed = parseNvsRangeEntry(raw);
    if (!parsed) {
      continue;
    }
    if (!ranges.some((existing) => existing.start === parsed.start && existing.end === parsed.end)) {
      ranges.push(parsed);
    }
  }
  return ranges;
}

// 解析调用方传入的 nvsRange / nvsRanges 校验选项，非法区间立即报错拒绝。
function resolveValidatedNvsRanges(options = {}) {
  const rawList = [];
  if (options.nvsRange !== undefined && options.nvsRange !== null) {
    const parsed = parseNvsRangeEntry(options.nvsRange);
    if (!parsed) {
      failInvalid("nvsRange must be a valid [start, end] pair or { start, end } object");
    }
    rawList.push(parsed);
  }
  if (options.nvsRanges !== undefined && options.nvsRanges !== null) {
    if (!Array.isArray(options.nvsRanges)) {
      failInvalid("nvsRanges must be an array");
    }
    for (const item of options.nvsRanges) {
      const parsed = parseNvsRangeEntry(item);
      if (!parsed) {
        failInvalid("each entry in nvsRanges must be a valid [start, end] range");
      }
      rawList.push(parsed);
    }
  }
  return normalizeNvsRanges(rawList);
}

// 解析并验证当前分片列表中的有效分区表偏移界标。
function resolvePartitionTableMarker(parts, options = {}) {
  const explicitOffset = options?.partitionTableOffset;
  if (explicitOffset !== undefined && explicitOffset !== null) {
    if (!Number.isInteger(explicitOffset) || explicitOffset < 0) {
      return { ptOffset: null, hasMarker: false };
    }
    return {
      ptOffset: explicitOffset,
      hasMarker: parts.some((p) => p?.offset === explicitOffset),
    };
  }

  if (parts.some((p) => p?.offset === PARTITION_TABLE_OFFSET)) {
    return { ptOffset: PARTITION_TABLE_OFFSET, hasMarker: true };
  }

  // 兼容 0x10000 分区表布局：存在 0x10000 分片且后面还有至少一个应用或数据分片
  if (
    parts.some((p) => p?.offset === PARTITION_TABLE_OFFSET_ALT)
    && parts.some((p) => Number.isInteger(p?.offset) && p.offset > PARTITION_TABLE_OFFSET_ALT)
  ) {
    return { ptOffset: PARTITION_TABLE_OFFSET_ALT, hasMarker: true };
  }

  return { ptOffset: null, hasMarker: false };
}

// 校验分片数组是否与给定 NVS 保护区间存在合并覆盖或重叠风险。
export function hasNvsOverlap(
  parts,
  nvsRanges = [{ start: NVS_RANGE_START, end: NVS_RANGE_END }],
  options = {},
) {
  if (!Array.isArray(parts) || !parts.length) return true;
  if (parts.length === 1 && parts[0]?.offset === 0) return true;

  const ranges = normalizeNvsRanges(nvsRanges);
  const { ptOffset, hasMarker } = resolvePartitionTableMarker(parts, options);

  for (const part of parts) {
    const offset = part?.offset;
    if (!Number.isInteger(offset) || offset < 0) return true;

    const hasRawSize = part.size !== undefined && part.size !== null;
    const hasValidSize = Number.isInteger(part.size) && part.size > 0;
    if (hasRawSize && !hasValidSize) return true;

    for (const range of ranges) {
      if (offset >= range.start && offset < range.end) {
        return true;
      }
      if (hasValidSize) {
        if (intervalsOverlap(offset, offset + part.size, range.start, range.end)) {
          return true;
        }
        continue;
      }

      // 前导分片偏移小于当前 NVS 区间起始地址且未显式限定安全尺寸时的防护判断：
      if (offset < range.start) {
        const hasPostNvsPart = parts.some((p) => Number.isInteger(p?.offset) && p.offset >= range.end);
        // 仅含前导分片而无该 NVS 区间之后的后续应用分区，属于合并全片或异常残缺包
        if (!hasPostNvsPart) return true;
        // 缺少有效分区表界标，无法保证其未合并覆盖 NVS
        if (!hasMarker || ptOffset === null) return true;
        // 偏移大于分区表且位于 NVS 区间之前却未标明大小，极易越界覆盖 NVS
        if (offset > ptOffset) return true;
        // 若分区表界标位于当前 NVS 区间之后，仅当 0x10000 布局护航默认 [0x9000, 0xf000) 时放行标准引导区（<= 0x1000）
        if (offset < ptOffset && range.start < ptOffset) {
          const isValidHighPtBoot = ptOffset === PARTITION_TABLE_OFFSET_ALT
            && range.start >= NVS_RANGE_START
            && offset <= MAX_BOOTLOADER_OFFSET;
          if (!isValidHighPtBoot) {
            return true;
          }
        }
      }
    }
  }
  return false;
}

// 校验完整 manifest 对象；不合法时抛出 LocalizedError，合法返回 true。
export function validateManifest(manifest, options = {}) {
  if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) {
    failInvalid("manifest must be a JSON object");
  }
  if (manifest.new_install_improv_wait_time !== 0) {
    failInvalid("new_install_improv_wait_time must be 0");
  }
  if (!Number.isInteger(manifest.min_flash_bytes) || manifest.min_flash_bytes <= 0) {
    failInvalid("min_flash_bytes must be a positive integer");
  }
  if (!Array.isArray(manifest.builds) || manifest.builds.length === 0) {
    failInvalid("builds must be a non-empty array");
  }
  if (options.partitionTableOffset !== undefined && options.partitionTableOffset !== null) {
    if (!Number.isInteger(options.partitionTableOffset) || options.partitionTableOffset < 0) {
      failInvalid("partitionTableOffset must be a non-negative integer");
    }
  }

  const nvsRanges = resolveValidatedNvsRanges(options);

  for (const build of manifest.builds) {
    if (!build || typeof build !== "object" || Array.isArray(build)) {
      failInvalid("each build entry must be an object");
    }
    if (!Array.isArray(build.parts) || build.parts.length === 0) {
      failInvalid("build.parts must be a non-empty array");
    }
    const seenOffsets = new Set();
    const allParts = [];
    for (const part of build.parts) {
      if (!part || typeof part !== "object" || Array.isArray(part)) {
        failInvalid("each part must be an object");
      }
      if (typeof part.path !== "string" || !part.path.trim()) {
        failInvalid("part.path must be a non-empty string");
      }
      if (!Number.isInteger(part.offset) || part.offset < 0) {
        failInvalid("part.offset must be a non-negative integer");
      }
      if (part.offset >= manifest.min_flash_bytes) {
        failInvalid(
          `part ${part.path} offset 0x${part.offset.toString(16)} `
          + `exceeds min_flash_bytes 0x${manifest.min_flash_bytes.toString(16)}`,
        );
      }
      if (seenOffsets.has(part.offset)) {
        failInvalid(`duplicate part offset 0x${part.offset.toString(16)}`);
      }
      seenOffsets.add(part.offset);
      let partEnd = null;
      if (part.size !== undefined && part.size !== null) {
        if (!Number.isInteger(part.size) || part.size <= 0) {
          failInvalid("part.size must be a positive integer when provided");
        }
        if (part.offset + part.size > manifest.min_flash_bytes) {
          failInvalid(
            `part ${part.path} [0x${part.offset.toString(16)}, 0x${(part.offset + part.size).toString(16)}) `
            + `exceeds min_flash_bytes 0x${manifest.min_flash_bytes.toString(16)}`,
          );
        }
        partEnd = part.offset + part.size;
      }
      allParts.push({
        start: part.offset,
        end: partEnd,
        path: part.path,
      });
    }

    if (build.parts.length === 1 && build.parts[0].offset === 0) {
      failNvs();
    }
    if (hasNvsOverlap(build.parts, nvsRanges, options)) {
      failNvs();
    }

    // 检查全部分片区间是否存在地址自重叠（覆盖“带尺寸分片覆盖后续带尺寸或无尺寸分片”全场景）
    allParts.sort((a, b) => a.start - b.start || (a.end ?? a.start) - (b.end ?? b.start));
    for (let i = 1; i < allParts.length; i += 1) {
      const prev = allParts[i - 1];
      const curr = allParts[i];
      if (prev.end !== null && prev.end > curr.start) {
        const currEndDesc = curr.end !== null ? `0x${curr.end.toString(16)}` : "unknown";
        failInvalid(
          `overlapping parts: ${prev.path} [0x${prev.start.toString(16)}, 0x${prev.end.toString(16)}) `
          + `and ${curr.path} [0x${curr.start.toString(16)}, ${currEndDesc})`,
        );
      }
    }
  }

  return true;
}
