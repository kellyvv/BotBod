// 板卡清单加载控制器：防快速切换板卡并发竞态，并在加载后立即执行清单安全性校验。

import { LocalizedError } from "./i18n.js";
import { validateManifest } from "./manifest-validator.js";

function buildValidationOptions(board) {
  if (!board || typeof board !== "object") {
    return {};
  }
  const options = {};
  if (board.nvs_range !== undefined && board.nvs_range !== null) {
    options.nvsRange = board.nvs_range;
  }
  if (board.nvs_ranges !== undefined && board.nvs_ranges !== null) {
    options.nvsRanges = board.nvs_ranges;
  }
  if (board.partition_table_offset !== undefined && board.partition_table_offset !== null) {
    options.partitionTableOffset = board.partition_table_offset;
  }
  return options;
}

export function createManifestLoader({
  boards,
  select,
  button,
  pacing = null,
  showBoardNote = () => {},
  onWorn = () => {},
  onAllPorts = () => {},
  onManifestError = () => {},
  onInstallDisabled = () => {},
  fetchImpl = (...args) => globalThis.fetch(...args),
  validate = validateManifest,
} = {}) {
  let board = null;
  let manifest = null;
  let minFlashBytes = 0;
  let manifestRequest = 0;
  let status = "idle";

  function failManifest(error, nextStatus = "invalid") {
    manifest = null;
    minFlashBytes = 0;
    status = nextStatus;
    button?.removeAttribute?.("manifest");
    onInstallDisabled(true);
    const wrapped = error instanceof LocalizedError
      ? error
      : new LocalizedError("manifest.invalid", { reason: error?.message || "invalid JSON" });
    onManifestError(wrapped);
    return true;
  }

  async function update() {
    const request = ++manifestRequest;
    board = boards.find((b) => b.board === select.value) ?? null;
    if (!board) {
      manifest = null;
      minFlashBytes = 0;
      onInstallDisabled(true);
      return false;
    }

    const manifestPath = `firmware/${board.board}/manifest.json`;
    button?.removeAttribute?.("manifest");
    onInstallDisabled(true);
    pacing?.set(board.pacing ?? null);
    showBoardNote();
    onWorn(Boolean(board.worn));
    onAllPorts(Boolean(board.usb));

    manifest = null;
    minFlashBytes = 0;
    status = "loading";
    onManifestError("");

    let response;
    try {
      response = await fetchImpl(manifestPath);
    } catch (error) {
      if (request !== manifestRequest) return false;
      return failManifest(error);
    }

    // 若异步请求返回期间用户已切换到其他板卡，则丢弃过期结果。
    if (request !== manifestRequest) return false;

    if (response?.status === 404) {
      // 缺少固件安装清单时严禁启用烧录按钮，防止误导用户可刷写
      return failManifest(new LocalizedError("manifest.missing", { board: board.board }), "missing");
    }

    if (!response || response.ok === false) {
      return failManifest(new Error(`HTTP ${response?.status ?? "error"}`));
    }

    let loaded;
    try {
      loaded = await response.json();
      if (request !== manifestRequest) return false;
      const validationOptions = buildValidationOptions(board);
      if (Object.keys(validationOptions).length > 0) {
        validate(loaded, validationOptions);
      } else {
        validate(loaded);
      }
    } catch (error) {
      if (request !== manifestRequest) return false;
      return failManifest(error);
    }

    manifest = loaded;
    minFlashBytes = loaded.min_flash_bytes ?? 0;
    status = "ready";
    button?.setAttribute("manifest", manifestPath);
    onInstallDisabled(false);
    return true;
  }

  return {
    update,
    currentBoard: () => board,
    currentManifest: () => manifest,
    minimumFlashBytes: () => minFlashBytes,
    boardStatus: () => status,
  };
}
