// BotBod 网页烧录与配置台纯函数核心逻辑（无浏览器 DOM / Web Serial 依赖）
// 包含：同步 SHA-256、凭据与串口日志脱敏、固件版本号解析比对、中止状态提示、会话日志及日志文件名生成。

import { message } from "./i18n.js";

// ---- 同步 SHA-256 实现（每条日志写入时即时完成脱敏指纹计算） ----

const K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

const SHA256_W = new Uint32Array(64);
const SHA256_BLOCK64 = new Uint8Array(64);
const SHA256_VIEW64 = new DataView(SHA256_BLOCK64.buffer);
const UTF8_ENCODER = new TextEncoder();

export function sha256Hex(bytes) {
  const bitLen = bytes.length * 8;
  let padded;
  let view;
  if (bytes.length <= 55) {
    SHA256_BLOCK64.fill(0);
    SHA256_BLOCK64.set(bytes);
    SHA256_BLOCK64[bytes.length] = 0x80;
    SHA256_VIEW64.setUint32(56, Math.floor(bitLen / 0x100000000));
    SHA256_VIEW64.setUint32(60, bitLen >>> 0);
    padded = SHA256_BLOCK64;
    view = SHA256_VIEW64;
  } else {
    padded = new Uint8Array(((bytes.length + 9 + 63) >> 6) << 6);
    padded.set(bytes);
    padded[bytes.length] = 0x80;
    view = new DataView(padded.buffer);
    view.setUint32(padded.length - 8, Math.floor(bitLen / 0x100000000));
    view.setUint32(padded.length - 4, bitLen >>> 0);
  }
  let h0 = 0x6a09e667;
  let h1 = 0xbb67ae85;
  let h2 = 0x3c6ef372;
  let h3 = 0xa54ff53a;
  let h4 = 0x510e527f;
  let h5 = 0x9b05688c;
  let h6 = 0x1f83d9ab;
  let h7 = 0x5be0cd19;
  const w = SHA256_W;
  for (let off = 0; off < padded.length; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4);
    for (let i = 16; i < 64; i++) {
      const x15 = w[i - 15];
      const s0 = ((x15 >>> 7) | (x15 << 25)) ^ ((x15 >>> 18) | (x15 << 14)) ^ (x15 >>> 3);
      const x2 = w[i - 2];
      const s1 = ((x2 >>> 17) | (x2 << 15)) ^ ((x2 >>> 19) | (x2 << 13)) ^ (x2 >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0;
    let b = h1;
    let c = h2;
    let d = h3;
    let e = h4;
    let f = h5;
    let g = h6;
    let hh = h7;
    for (let i = 0; i < 64; i++) {
      const s1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const t1 = (hh + s1 + ((e & f) ^ (~e & g)) + K[i] + w[i]) >>> 0;
      const s0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const t2 = (s0 + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
      hh = g;
      g = f;
      f = e;
      e = (d + t1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (t1 + t2) >>> 0;
    }
    h0 = (h0 + a) >>> 0;
    h1 = (h1 + b) >>> 0;
    h2 = (h2 + c) >>> 0;
    h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0;
    h5 = (h5 + f) >>> 0;
    h6 = (h6 + g) >>> 0;
    h7 = (h7 + hh) >>> 0;
  }
  return (
    h0.toString(16).padStart(8, "0") +
    h1.toString(16).padStart(8, "0") +
    h2.toString(16).padStart(8, "0") +
    h3.toString(16).padStart(8, "0") +
    h4.toString(16).padStart(8, "0") +
    h5.toString(16).padStart(8, "0") +
    h6.toString(16).padStart(8, "0") +
    h7.toString(16).padStart(8, "0")
  );
}

// ---- 凭据与敏感信息脱敏（与固件端及审计规范指纹格式严格一致） ----

const SECRET_KEY_PATTERN =
  "(?:access|auth|bot|csrf|device|hub|mcp|oauth|refresh|sdk|verification|vm_auth)_token" +
  "|(?:admin|console|current|new|wifi)_password" +
  "|(?:app|client|signing|webhook)_secret" +
  "|(?:api|encrypt|proof)_key" +
  "|passphrase|password|psk|secret|token";

const ASSIGN_KEYS = `botbod_token|${SECRET_KEY_PATTERN}`;
const JSON_KEY_GROUP = SECRET_KEY_PATTERN;

const REDACTED_TAG_SRC = "<redacted: (?:none|\\d+ chars, sha256 [0-9a-f]{8})>";
const REDACTED_VALUE_RE = new RegExp(`^${REDACTED_TAG_SRC}$`);

const BS = "\\\\";
const B1_DQ = `${BS}"`;
const B1_SQ = `${BS}'`;
const B3_DQ = `${BS.repeat(3)}"`;
const B3_SQ = `${BS.repeat(3)}'`;

// 构建外层双层转义、单层转义与普通引号六分支（各分支前缀严格互斥，线性匹配无回溯爆炸）
function quotedValueBranches() {
  const non2xDq = `[^"${BS}\\r\\n]`;
  const non2xSq = `[^'${BS}\\r\\n]`;
  const body2xDq = `((?:${non2xDq}|${BS.repeat(8)}|${BS.repeat(7)}"|(?:${BS}){1,7}${non2xDq})+)((?:${B3_DQ})?)`;
  const body2xSq = `((?:${non2xSq}|${BS.repeat(8)}|${BS.repeat(7)}'|(?:${BS}){1,7}${non2xSq})+)((?:${B3_SQ})?)`;
  const body1xDq = `((?:[^"${BS}\\r\\n]|${BS.repeat(4)}|${BS.repeat(3)}[^${BS}\\r\\n]|${BS.repeat(2)}[^${BS}\\r\\n]|${BS}[^"${BS}\\r\\n])+)((?:${B1_DQ})?)`;
  const body1xSq = `((?:[^'${BS}\\r\\n]|${BS.repeat(4)}|${BS.repeat(3)}[^${BS}\\r\\n]|${BS.repeat(2)}[^${BS}\\r\\n]|${BS}[^'${BS}\\r\\n])+)((?:${B1_SQ})?)`;
  return (
    `${B3_DQ}${body2xDq}` +
    `|${B3_SQ}${body2xSq}` +
    `|${B1_DQ}${body1xDq}` +
    `|${B1_SQ}${body1xSq}` +
    `|"((?:[^"${BS}\\r\\n]|${BS}[^\\r\\n])+)("?)` +
    `|'((?:[^'${BS}\\r\\n]|${BS}[^\\r\\n])+)('?)`
  );
}

const QUOTED_STICKY_RE = new RegExp(quotedValueBranches(), "y");
const REDACTED_TAG_STICKY_RE = new RegExp(REDACTED_TAG_SRC, "y");
const FORGED_REDACTED_STICKY_RE = /<+redacted:/iy;
const COMPARE_OP_STICKY_RE = /(?:<=|>=|<>|<|>)/y;
const DECADE_ABBR_RE = /\d{2,4}s(?![A-Za-z0-9])/iy;
const STANDALONE_TOKEN_STICKY_RE = /(?=[A-Za-z0-9._~+/=-]*[A-Z0-9._~+/=-]|[A-Za-z0-9._~+/=-]{12,})[A-Za-z0-9._~+/=-]+/y;
const STANDALONE_PROSE_PAREN_RE = /^[a-z]+(?: [a-z]+)*$/;
const STANDALONE_SENSITIVE_WORD_RE = /\b(?:secret|token|password|passphrase|passwd|psk|apikey|api_key|credential|auth)\b/;
const BEARER_HEAD_AT_RE = /\bbearer(?:\s+|[:=])/iy;
const AFTER_NUM_COMPARE_RE = /(?:==|!=|<=|>=|<>|<|>)/y;
const TOKEN_OR_IDENT_RE = /[A-Za-z_][A-Za-z0-9_.]*/y;

const BOTBOD_TOKEN = /(?<![A-Za-z0-9])bb(?:sdk|dt|rt|vm|mcp|con|adm|tok)_[A-Za-z0-9._~+/-]{4,}/g;
const BEARER_CONTEXT_HEAD = /(?:\bauthorization\s*:\s*bearer\s+|\bbearer\s*[:=]\s*)/gi;
const BEARER_STANDALONE_HEAD = /\bBearer\s+/g;
// 支持标准引号、外层双层转义引号及跨行截断 JSON 敏感键脱敏（各分支前缀严格互斥以防回溯爆炸）
const JSON_FIELD = new RegExp(
  `(?:` +
    `("(?:${JSON_KEY_GROUP})"\\s*:\\s*)"((?:[^"\\\\]|\\\\[\\s\\S])*)("?)` +
    `|('(?:${JSON_KEY_GROUP})'\\s*:\\s*)'((?:[^'\\\\]|\\\\[\\s\\S])*)('?)` +
    `|(\\\\"(?:${JSON_KEY_GROUP})\\\\"\\s*:\\s*)\\\\"((?:[^"\\\\]|\\\\\\\\\\\\\\\\|\\\\\\\\\\\\[^\\\\]|\\\\\\\\[^\\\\]|\\\\[^"\\\\])*)((?:\\\\")?)` +
    `|(\\\\'(?:${JSON_KEY_GROUP})\\\\'\\s*:\\s*)\\\\'((?:[^'\\\\]|\\\\\\\\\\\\\\\\|\\\\\\\\\\\\[^\\\\]|\\\\\\\\[^\\\\]|\\\\[^'\\\\])*)((?:\\\\')?)` +
  `)`,
  "gi",
);
const URL_CREDS = /((?:https?|wss?):\/\/[^:@/\s"'<>\\]*:)([^@/\s"'\\]+)(@)/gi;
const QUERY_SECRET_HEAD = new RegExp(`[?&#](?:${ASSIGN_KEYS})=`, "gi");
const CONSOLE_SET_HEAD = new RegExp(`(?<![A-Za-z0-9])(?:${ASSIGN_KEYS})=`, "gi");
// Wi-Fi 密码可能包含空格，整行其余部分均需脱敏
const CONSOLE_PASS = /((?:^|[>\s])(?:wifi\.pass=|wifi=[^,\r\n]*,))([^\r\n]+)/gi;

const CONTINUATION_BY_QUOTE = {
  '"': /^((?:[^"\\]|\\[\s\S])*)("?)/,
  "'": /^((?:[^'\\]|\\[\s\S])*)('?)/,
  '\\"': /^((?:[^\\]|\\\\\\\\|\\\\\\[^\\]|\\\\[^\\]|\\[^"\\])*)((?:\\")?)/,
  "\\'": /^((?:[^\\]|\\\\\\\\|\\\\\\[^\\]|\\\\[^\\]|\\[^'\\])*)((?:\\')?)/,
};

// 统一返回 "none" 或 "<N> chars, sha256 <8位小写十六进制>"
export function fingerprint(secret) {
  if (!secret) return "none";
  const bytes = typeof secret === "string" ? UTF8_ENCODER.encode(secret) : secret;
  return `${bytes.length} chars, sha256 ${sha256Hex(bytes).slice(0, 8)}`;
}

const mask = (secret) => `<redacted: ${fingerprint(secret)}>`;

// 带区间缓存的水平空白跳过函数，确保多次探测均保持严格线性时间复杂度
function getNextNonWs(text, from, wsCache) {
  if (from >= wsCache.start && from <= wsCache.end) return wsCache.end;
  let j = from;
  while (j < text.length && (text[j] === " " || text[j] === "\t")) j++;
  wsCache.start = from;
  wsCache.end = j;
  return j;
}

const isAsciiLetter = (ch) => (ch >= "A" && ch <= "Z") || (ch >= "a" && ch <= "z");
const isDigit = (ch) => ch >= "0" && ch <= "9";
const isWordStart = (ch) => isAsciiLetter(ch) || ch === "_";
const isWordOrDot = (ch) => isWordStart(ch) || isDigit(ch) || ch === ".";

// 零分配判定 pos 处是否为 key= 赋值起始
function isAssignKeyAt(text, pos) {
  if (pos >= text.length || !isWordStart(text[pos])) return false;
  let p = pos + 1;
  while (p < text.length && isWordOrDot(text[p])) p++;
  return p < text.length && text[p] === "=";
}

const toLowerCharCode = (ch) => {
  const c = ch.charCodeAt(0);
  return c >= 65 && c <= 90 ? c + 32 : c;
};

// 零分配匹配严格尾部字面参数（ok/true/false/null/0/1），返回匹配长度或 0
function matchStrictTailArgLen(text, pos) {
  if (pos >= text.length) return 0;
  const ch = text[pos];
  if (ch === "0" || ch === "1") return 1;
  const c0 = toLowerCharCode(ch);
  // 111='o', 107='k'
  if (c0 === 111) {
    return pos + 1 < text.length && toLowerCharCode(text[pos + 1]) === 107 ? 2 : 0;
  }
  // 116='t', 114='r', 117='u', 101='e'
  if (c0 === 116) {
    return pos + 3 < text.length &&
      toLowerCharCode(text[pos + 1]) === 114 &&
      toLowerCharCode(text[pos + 2]) === 117 &&
      toLowerCharCode(text[pos + 3]) === 101
      ? 4
      : 0;
  }
  // 110='n', 117='u', 108='l'
  if (c0 === 110) {
    return pos + 3 < text.length &&
      toLowerCharCode(text[pos + 1]) === 117 &&
      toLowerCharCode(text[pos + 2]) === 108 &&
      toLowerCharCode(text[pos + 3]) === 108
      ? 4
      : 0;
  }
  // 102='f', 97='a', 108='l', 115='s', 101='e'
  if (c0 === 102) {
    return pos + 4 < text.length &&
      toLowerCharCode(text[pos + 1]) === 97 &&
      toLowerCharCode(text[pos + 2]) === 108 &&
      toLowerCharCode(text[pos + 3]) === 115 &&
      toLowerCharCode(text[pos + 4]) === 101
      ? 5
      : 0;
  }
  return 0;
}

// 零分配匹配常规尾部字面参数（标识符或纯数字），返回匹配长度或 0
function matchNormalTailArgLen(text, pos) {
  if (pos >= text.length) return 0;
  const ch = text[pos];
  if (isWordStart(ch)) {
    let p = pos + 1;
    while (p < text.length && (isWordStart(text[p]) || isDigit(text[p]))) p++;
    return p - pos;
  }
  if (isDigit(ch)) {
    let p = pos + 1;
    while (p < text.length && isDigit(text[p])) p++;
    return p - pos;
  }
  return 0;
}

const isCloseBracket = (ch) => ch === ")" || ch === "]" || ch === "}";
const isHorizontalOrNewlineWs = (ch) => ch === " " || ch === "\t" || ch === "\r" || ch === "\n";

// 单调区间缓存跳过连续闭括号 )]}，保证反复边界校验的均摊时间为 O(1)
function skipCloseBrackets(text, from, closeBracketCache) {
  if (from >= closeBracketCache.start && from <= closeBracketCache.end) return closeBracketCache.end;
  let j = from;
  while (j < text.length && isCloseBracket(text[j])) j++;
  closeBracketCache.start = from;
  closeBracketCache.end = j;
  return j;
}

// 单调增量追踪当前行外层开引号栈，仅在结构包裹起点语境入栈，豁免所有格、缩写与孤立撇号
function createOuterQuoteTracker(text) {
  let cursor = 0;
  let bsCount = 0;
  let lastNonWsCh = "";
  let lastWasOpenQuote = false;
  let version = 0;
  let versionStart = 0;
  const stack = [];

  const isWrapStartContext = (prevIdx, qChar, curPos) => {
    const prevIsWrapChar =
      prevIdx < 0 ||
      "=:,;([{".includes(text[prevIdx]) ||
      lastWasOpenQuote ||
      ((text[prevIdx] === " " || text[prevIdx] === "\t") &&
        (lastNonWsCh === "" || "=:,;([{\"'".includes(lastNonWsCh)));
    if (!prevIsWrapChar) return false;
    if (qChar === "'") {
      // 豁免孤立撇号（如 ' ）及年代缩写（如 '90s，含行首位置）
      if (curPos + 1 >= text.length || " \t\r\n".includes(text[curPos + 1])) return false;
      DECADE_ABBR_RE.lastIndex = curPos + 1;
      if (DECADE_ABBR_RE.test(text)) return false;
    }
    return true;
  };

  return {
    advanceTo(limit) {
      while (cursor < limit) {
        const ch = text[cursor];
        if (ch === "\r" || ch === "\n") {
          stack.length = 0;
          bsCount = 0;
          lastNonWsCh = "";
          lastWasOpenQuote = false;
          version++;
          versionStart = cursor + 1;
        } else if (ch === "\\") {
          bsCount++;
          lastWasOpenQuote = false;
        } else if (ch === '"' || ch === "'") {
          let opened = false;
          if (bsCount % 2 === 0) {
            const idx = stack.lastIndexOf(ch);
            if (idx !== -1) {
              stack.length = idx;
              version++;
              versionStart = cursor + 1;
            } else if (isWrapStartContext(cursor - 1, ch, cursor)) {
              stack.push(ch);
              opened = true;
              version++;
              versionStart = cursor + 1;
            }
          } else if (bsCount === 1 && stack.length > 0) {
            const q = `\\${ch}`;
            const idx = stack.lastIndexOf(q);
            if (idx !== -1) {
              stack.length = idx;
              version++;
              versionStart = cursor + 1;
            } else if (isWrapStartContext(cursor - 2, q, cursor)) {
              stack.push(q);
              opened = true;
              version++;
              versionStart = cursor + 1;
            }
          }
          bsCount = 0;
          lastNonWsCh = ch;
          lastWasOpenQuote = opened;
        } else {
          bsCount = 0;
          lastWasOpenQuote = false;
          if (ch !== " " && ch !== "\t") lastNonWsCh = ch;
        }
        cursor++;
      }
    },
    has(q) {
      return stack.includes(q);
    },
    isEmpty() {
      return stack.length === 0;
    },
    get version() {
      return version;
    },
    get versionStart() {
      return versionStart;
    },
  };
}

// 判断在索引 i 处是否遇到匹配当前行外层开引号的闭合定界符（要求后续紧跟结构结束符）
function isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache) {
  const ch = text[i];
  if ((ch === '"' || ch === "'") && trailingBs % 2 === 0 && tracker.has(ch)) {
    const next = getNextNonWs(text, i + 1, wsCache);
    return next >= text.length || '",}])\r\n'.includes(text[next]);
  }
  if (ch === "\\" && trailingBs % 4 === 0 && i + 1 < text.length) {
    const q = text[i + 1];
    if ((q === '"' || q === "'") && tracker.has(`\\${q}`)) {
      const next = getNextNonWs(text, i + 2, wsCache);
      return next >= text.length || '",}])\r\n'.includes(text[next]);
    }
  }
  return false;
}

// 判定 , ; ) } ] 是否为真正安全的结构分隔符（要求其后紧跟空白、换行、结尾、外层闭合引号或落回上述边界的连续闭括号）
function isPunctuationBoundaryAt(text, idx, tracker, wsCache, closeBracketCache) {
  const ch = text[idx];
  let j = idx + 1;
  if (j >= text.length) return true;
  const next = text[j];
  if (next === "\r" || next === "\n" || next === " " || next === "\t") return true;
  if (isOuterCloseQuoteAt(text, j, 0, tracker, wsCache)) return true;

  if (")]}".includes(next)) {
    j = skipCloseBrackets(text, j, closeBracketCache);
    if (j >= text.length) return true;
    const afterClose = text[j];
    if (afterClose === "\r" || afterClose === "\n" || afterClose === " " || afterClose === "\t") return true;
    if (isOuterCloseQuoteAt(text, j, 0, tracker, wsCache)) return true;
    if (")]}".includes(ch) && (afterClose === "," || afterClose === ";")) {
      const afterSep = j + 1;
      if (afterSep >= text.length) return true;
      const sepNext = text[afterSep];
      if (sepNext === "\r" || sepNext === "\n" || sepNext === " " || sepNext === "\t") return true;
      return isOuterCloseQuoteAt(text, afterSep, 0, tracker, wsCache);
    }
    return false;
  }

  return false;
}

// 校验 ) 后是否紧跟合法的调用结束边界（用于过滤 )leaked、)>leaked 等粘连字符）
function isValidCloseParenSyntax(text, parenIdx, tracker, wsCache, closeBracketCache) {
  if (parenIdx + 1 >= text.length) return true;
  const nextCh = text[parenIdx + 1];
  if (isHorizontalOrNewlineWs(nextCh)) return true;
  if (isOuterCloseQuoteAt(text, parenIdx + 1, 0, tracker, wsCache)) return true;
  if (isCloseBracket(nextCh)) return isPunctuationBoundaryAt(text, parenIdx, tracker, wsCache, closeBracketCache);
  if (nextCh === "," || nextCh === ";") {
    const afterSep = parenIdx + 2;
    if (afterSep >= text.length) return true;
    const sepNext = text[afterSep];
    if (isHorizontalOrNewlineWs(sepNext)) return true;
    if (isOuterCloseQuoteAt(text, afterSep, 0, tracker, wsCache)) return true;
    if (isCloseBracket(sepNext)) return isPunctuationBoundaryAt(text, parenIdx + 1, tracker, wsCache, closeBracketCache);
    return false;
  }
  return false;
}

// 按需对当前相同外层引号上下文区间建构括号作用域父链与配对跳表（单调 O(L) 扫描）
function ensureConsoleSetScopeIndex(text, from, tracker, wsCache, hintCache) {
  const si = hintCache.scopeIndex;
  const ver = tracker.version;
  const segStart = Math.min(tracker.versionStart, from);
  const hasOuterQuote = !tracker.isEmpty();

  let segEnd = segStart;
  let trailingBs = 0;
  while (segEnd < text.length) {
    const ch = text[segEnd];
    if (ch === "\r" || ch === "\n" || (hasOuterQuote && isOuterCloseQuoteAt(text, segEnd, trailingBs, tracker, wsCache))) {
      break;
    }
    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    segEnd++;
  }

  const segLen = segEnd - segStart;
  if (si.parentOpen.length < segLen) {
    const cap = Math.max(segLen, si.parentOpen.length * 2, 256);
    si.parentOpen = new Int32Array(cap);
    si.matchClose = new Int32Array(cap);
  }

  const openStack = si.openStack;
  openStack.length = 0;
  for (let off = 0; off < segLen; off++) {
    const ch = text[segStart + off];
    si.matchClose[off] = -1;
    if (ch === "(") {
      si.parentOpen[off] = openStack.length > 0 ? openStack[openStack.length - 1] : -1;
      openStack.push(segStart + off);
    } else if (ch === ")") {
      if (openStack.length > 0) {
        const openIdx = openStack.pop();
        si.matchClose[openIdx - segStart] = segStart + off;
      }
      si.parentOpen[off] = openStack.length > 0 ? openStack[openStack.length - 1] : -1;
    } else {
      si.parentOpen[off] = openStack.length > 0 ? openStack[openStack.length - 1] : -1;
    }
  }
  openStack.length = 0;

  si.version = ver;
  si.segStart = segStart;
  si.segEnd = segEnd;
  si.wsNoGtRoot.start = -1;
  si.wsNoGtRoot.end = -1;
  si.wsNoGtRoot.found = false;
  si.wsNoGtRoot.firstLt = -1;
  si.afterNoGtRoot.start = -1;
  si.afterNoGtRoot.end = -1;
  si.afterNoGtRoot.found = false;
  si.afterNoGtRoot.firstLt = -1;
  si.afterGtRoot.start = -1;
  si.afterGtRoot.end = -1;
  si.afterGtRoot.found = false;
  si.afterGtRoot.firstLt = -1;
  si.wsNoGtMap.clear();
  si.afterNoGtMap.clear();
  si.afterGtMap.clear();
  si.angleJump.clear();

  const apc = hintCache.afterParen;
  apc.version = -1;
  apc.start = -1;
  apc.chainEnd = -1;
  apc.result = -1;
  apc.continuesNoGt = -1;
  apc.continuesGt = -1;
}

// 获取指定括号作用域与前瞻模式对应的隔离缓存槽
function getScopeSlot(si, scopeOpen, allowGt, forAfterParen) {
  if (scopeOpen === -1) {
    return allowGt ? si.afterGtRoot : forAfterParen ? si.afterNoGtRoot : si.wsNoGtRoot;
  }
  const map = allowGt ? si.afterGtMap : forAfterParen ? si.afterNoGtMap : si.wsNoGtMap;
  let slot = map.get(scopeOpen);
  if (!slot) {
    slot = { start: -1, end: -1, found: false, firstLt: -1 };
    map.set(scopeOpen, slot);
  }
  return slot;
}

// 在隔离的括号作用域与上下文版本内线性前瞻剩余 > 闭合或 CONSOLE_SET 参数结束边界
function queryConsoleSetScopeBoundary(
  text,
  from,
  scopeOpen,
  si,
  tracker,
  wsCache,
  closeBracketCache,
  hintCache,
  allowGt,
  forAfterParen,
) {
  if (from >= si.segEnd) {
    return !forAfterParen && si.segEnd < text.length && text[si.segEnd] !== "\r" && text[si.segEnd] !== "\n";
  }
  if (forAfterParen) {
    const afterStart = getNextNonWs(text, from, wsCache);
    if (afterStart >= si.segEnd || isAssignKeyAt(text, afterStart)) {
      return false;
    }
  }

  const slot = getScopeSlot(si, scopeOpen, allowGt, forAfterParen);
  if (from >= slot.start && from <= slot.end && (!allowGt || slot.firstLt === -1 || from <= slot.firstLt)) {
    return slot.found;
  }

  let j = from;
  let relAngleDepth = 0;
  let firstLt = -1;
  let crossedScope = false;
  const ltStack = allowGt ? [] : null;

  while (j < si.segEnd) {
    const ch = text[j];
    if (ch === "(") {
      const closeIdx = si.matchClose[j - si.segStart];
      if (closeIdx === -1) {
        if (!crossedScope) {
          slot.start = from;
          slot.end = si.segEnd;
          slot.found = false;
          slot.firstLt = firstLt;
        }
        return false;
      }
      j = closeIdx + 1;
      continue;
    }
    if (ch === ")") {
      if (isValidCloseParenSyntax(text, j, tracker, wsCache, closeBracketCache)) {
        if (!crossedScope) {
          slot.start = from;
          slot.end = j;
          slot.found = true;
          slot.firstLt = firstLt;
        }
        return true;
      }
      const outerScope = si.parentOpen[j - si.segStart];
      if (outerScope !== scopeOpen) {
        if (!allowGt || relAngleDepth === 0) {
          const res = queryConsoleSetScopeBoundary(
            text,
            j + 1,
            outerScope,
            si,
            tracker,
            wsCache,
            closeBracketCache,
            hintCache,
            allowGt,
            forAfterParen,
          );
          if (!crossedScope) {
            slot.start = from;
            slot.end = j;
            slot.found = res;
            slot.firstLt = firstLt;
          }
          return res;
        }
        crossedScope = true;
      }
    } else if (allowGt && ch === "<") {
      if (firstLt === -1) firstLt = j;
      const jumpedGt = si.angleJump.get(j);
      if (jumpedGt !== undefined) {
        j = jumpedGt + 1;
        continue;
      }
      ltStack.push(j);
      relAngleDepth++;
    } else if (allowGt && ch === ">") {
      if (relAngleDepth > 0) {
        relAngleDepth--;
        const openLt = ltStack.pop();
        if (openLt !== undefined) si.angleJump.set(openLt, j);
      } else {
        if (!crossedScope) {
          slot.start = from;
          slot.end = j;
          slot.found = true;
          slot.firstLt = firstLt;
        }
        return true;
      }
    } else if (ch === "," || ch === ";") {
      const afterSep = getNextNonWs(text, j + 1, wsCache);
      if (forAfterParen) {
        if (afterSep < si.segEnd) {
          if (isAssignKeyAt(text, afterSep)) {
            if (!crossedScope) {
              slot.start = from;
              slot.end = j;
              slot.found = false;
              slot.firstLt = firstLt;
            }
            return false;
          }
          const tailLen = ch === ";" ? matchStrictTailArgLen(text, afterSep) : matchNormalTailArgLen(text, afterSep);
          if (tailLen > 0) {
            const afterArg = getNextNonWs(text, afterSep + tailLen, wsCache);
            if (
              afterArg < si.segEnd &&
              text[afterArg] === ")" &&
              isValidCloseParenSyntax(text, afterArg, tracker, wsCache, closeBracketCache)
            ) {
              if (!crossedScope) {
                slot.start = from;
                slot.end = j;
                slot.found = true;
                slot.firstLt = firstLt;
              }
              return true;
            }
          }
        }
      } else {
        if (afterSep >= si.segEnd || isAssignKeyAt(text, afterSep)) {
          if (!crossedScope) {
            slot.start = from;
            slot.end = j;
            slot.found = true;
            slot.firstLt = firstLt;
          }
          return true;
        }
        const tailLen = ch === ";" ? matchStrictTailArgLen(text, afterSep) : matchNormalTailArgLen(text, afterSep);
        if (tailLen > 0) {
          const afterArg = getNextNonWs(text, afterSep + tailLen, wsCache);
          if (
            (afterArg < si.segEnd &&
              text[afterArg] === ")" &&
              isValidCloseParenSyntax(text, afterArg, tracker, wsCache, closeBracketCache)) ||
            (ch === ";" && afterArg >= si.segEnd)
          ) {
            if (!crossedScope) {
              slot.start = from;
              slot.end = j;
              slot.found = true;
              slot.firstLt = firstLt;
            }
            return true;
          }
        }
      }
    }
    j++;
  }

  const endFound = !forAfterParen && si.segEnd < text.length && text[si.segEnd] !== "\r" && text[si.segEnd] !== "\n";
  if (!crossedScope) {
    slot.start = from;
    slot.end = si.segEnd;
    slot.found = endFound;
    slot.firstLt = firstLt;
  }
  return endFound;
}

// 作用域隔离缓存检测同行外层引号前是否仍存在后续 > 闭合或 CONSOLE_SET 参数结束边界，杜绝 O(N^2) 前瞻与跨层污染
function hasRemainingConsoleSetBoundary(
  text,
  from,
  tracker,
  wsCache,
  closeBracketCache,
  hintCache,
  allowGt = false,
  forAfterParen = false,
) {
  const si = hintCache.scopeIndex;
  const ver = tracker.version;
  if (si.version === ver && from >= si.segStart && from < si.segEnd) {
    const scopeOpen = si.parentOpen[from - si.segStart];
    if (scopeOpen === -1) {
      if (forAfterParen) {
        const afterStart = getNextNonWs(text, from, wsCache);
        if (afterStart >= si.segEnd || isAssignKeyAt(text, afterStart)) return false;
      }
      const slot = allowGt ? si.afterGtRoot : forAfterParen ? si.afterNoGtRoot : si.wsNoGtRoot;
      if (from >= slot.start && from <= slot.end && (!allowGt || slot.firstLt === -1 || from <= slot.firstLt)) {
        return slot.found;
      }
      return queryConsoleSetScopeBoundary(
        text,
        from,
        -1,
        si,
        tracker,
        wsCache,
        closeBracketCache,
        hintCache,
        allowGt,
        forAfterParen,
      );
    }
    return queryConsoleSetScopeBoundary(
      text,
      from,
      scopeOpen,
      si,
      tracker,
      wsCache,
      closeBracketCache,
      hintCache,
      allowGt,
      forAfterParen,
    );
  }

  ensureConsoleSetScopeIndex(text, from, tracker, wsCache, hintCache);
  if (from >= si.segEnd) {
    return !forAfterParen && si.segEnd < text.length && text[si.segEnd] !== "\r" && text[si.segEnd] !== "\n";
  }
  const scopeOpen = si.parentOpen[from - si.segStart];
  return queryConsoleSetScopeBoundary(
    text,
    from,
    scopeOpen,
    si,
    tracker,
    wsCache,
    closeBracketCache,
    hintCache,
    allowGt,
    forAfterParen,
  );
}

// 判定合法脱敏指纹 <redacted: ...> 后的安全分隔字符，防止伪造粘连后缀逃逸
function isSafeAfterValidTag(text, endPos, ruleType, tracker, wsCache, closeBracketCache, hintCache) {
  if (endPos >= text.length) return true;
  const ch = text[endPos];
  if (ch === "\r" || ch === "\n" || ch === " " || ch === "\t") return true;
  if (isOuterCloseQuoteAt(text, endPos, 0, tracker, wsCache)) return true;
  if (ruleType === "QUERY_SECRET") return ch === "&" || ch === "#";
  if (ruleType === "CONSOLE_SET") {
    if (ch === "," || ch === ";" || ch === "&") {
      return isConsoleSetBoundary(text, endPos, 0, tracker, wsCache, 0, true, closeBracketCache, hintCache);
    }
    if (ch === ")") {
      return isConsoleSetBoundary(text, endPos, 0, tracker, wsCache, 0, false, closeBracketCache, hintCache);
    }
    return false;
  }
  if (",;)}]".includes(ch)) return isPunctuationBoundaryAt(text, endPos, tracker, wsCache, closeBracketCache);
  return false;
}

// 计算通过 isValidCloseParenSyntax 的闭括号之后用于检测剩余 CONSOLE_SET 边界的起点，无后续则返 -1（单调链缓存 O(1) 均摊）
function getAfterCloseParenCheckPos(text, parenIdx, tracker, wsCache, closeBracketCache, afterParenCache) {
  const ver = tracker.version;
  if (afterParenCache.version === ver && parenIdx >= afterParenCache.start && parenIdx <= afterParenCache.chainEnd) {
    return afterParenCache.result;
  }
  let curParen = parenIdx;
  let hops = 0;
  let res = -1;
  while (true) {
    let j = curParen + 1;
    if (j < text.length && isCloseBracket(text[j])) {
      j = skipCloseBrackets(text, j, closeBracketCache);
    }
    if (j >= text.length || text[j] === "\r" || text[j] === "\n") break;
    if (isOuterCloseQuoteAt(text, j, 0, tracker, wsCache)) break;
    const firstPos = j;
    let k = firstPos;
    if (text[k] === " " || text[k] === "\t") {
      k = getNextNonWs(text, k, wsCache);
      if (k >= text.length || text[k] === "\r" || text[k] === "\n" || isOuterCloseQuoteAt(text, k, 0, tracker, wsCache)) {
        break;
      }
    }
    const sep = text[k];
    if (sep !== "," && sep !== ";") {
      res = firstPos;
      break;
    }
    j = k + 1;
    if (j < text.length && isCloseBracket(text[j])) {
      j = skipCloseBrackets(text, j, closeBracketCache);
    }
    if (j >= text.length || text[j] === "\r" || text[j] === "\n") break;
    if (isOuterCloseQuoteAt(text, j, 0, tracker, wsCache)) break;
    // 若紧接合法严格尾参数并闭合右括号（如 , ok) 或 ; ok)），继续向前检验该右括号后是否仍有残留边界
    const afterSep = getNextNonWs(text, j, wsCache);
    if (afterSep >= text.length || text[afterSep] === "\r" || text[afterSep] === "\n") break;
    if (isOuterCloseQuoteAt(text, afterSep, 0, tracker, wsCache)) break;
    const tailLen = matchStrictTailArgLen(text, afterSep);
    if (tailLen > 0) {
      const afterArg = getNextNonWs(text, afterSep + tailLen, wsCache);
      if (
        afterArg < text.length &&
        text[afterArg] === ")" &&
        isValidCloseParenSyntax(text, afterArg, tracker, wsCache, closeBracketCache)
      ) {
        curParen = afterArg;
        hops++;
        continue;
      }
    }
    res = k === firstPos ? j : firstPos;
    break;
  }
  if (hops > 0) {
    afterParenCache.version = ver;
    afterParenCache.start = parenIdx;
    afterParenCache.chainEnd = curParen;
    afterParenCache.result = res;
    afterParenCache.continuesNoGt = -1;
    afterParenCache.continuesGt = -1;
  }
  return res;
}

// 判定 CONSOLE_SET 语句中是否到达真正的参数结束边界（下一个 key=、尾部字面参数或调用右括号）
function isConsoleSetBoundary(
  text,
  i,
  trailingBs,
  tracker,
  wsCache,
  parenDepth,
  inUnclosedAngle,
  closeBracketCache,
  hintCache,
) {
  if (i >= text.length) return true;
  const ch = text[i];
  if (ch === "\r" || ch === "\n") return true;
  if (isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache)) return true;

  if (ch === "," || ch === ";") {
    const afterSep = getNextNonWs(text, i + 1, wsCache);
    if (
      afterSep >= text.length ||
      text[afterSep] === "\r" ||
      text[afterSep] === "\n" ||
      isOuterCloseQuoteAt(text, afterSep, 0, tracker, wsCache)
    ) {
      return true;
    }
    if (isAssignKeyAt(text, afterSep)) return true;
    if (parenDepth === 0) {
      const tailLen =
        ch === ";" || inUnclosedAngle ? matchStrictTailArgLen(text, afterSep) : matchNormalTailArgLen(text, afterSep);
      if (tailLen > 0) {
        const afterArg = getNextNonWs(text, afterSep + tailLen, wsCache);
        if (
          afterArg >= text.length ||
          text[afterArg] === "\r" ||
          text[afterArg] === "\n" ||
          isOuterCloseQuoteAt(text, afterArg, 0, tracker, wsCache)
        ) {
          return true;
        }
        if (
          text[afterArg] === ")" &&
          isValidCloseParenSyntax(text, afterArg, tracker, wsCache, closeBracketCache)
        ) {
          const apc = hintCache.afterParen;
          const contKey = inUnclosedAngle ? "continuesGt" : "continuesNoGt";
          const checkPos = getAfterCloseParenCheckPos(text, afterArg, tracker, wsCache, closeBracketCache, apc);
          if (checkPos !== -1) {
            let hasRem;
            if (
              apc.version === tracker.version &&
              afterArg >= apc.start &&
              afterArg <= apc.chainEnd &&
              apc[contKey] !== -1
            ) {
              hasRem = apc[contKey] === 1;
            } else {
              hasRem = hasRemainingConsoleSetBoundary(
                text,
                checkPos,
                tracker,
                wsCache,
                closeBracketCache,
                hintCache,
                inUnclosedAngle,
                true,
              );
              if (apc.version === tracker.version && afterArg >= apc.start && afterArg <= apc.chainEnd) {
                apc[contKey] = hasRem ? 1 : 0;
              }
            }
            if (hasRem) return false;
          }
          return true;
        }
      }
    }
    return false;
  }

  if (ch === ")" && parenDepth === 0) {
    if (!isValidCloseParenSyntax(text, i, tracker, wsCache, closeBracketCache)) return false;
    const apc = hintCache.afterParen;
    const contKey = inUnclosedAngle ? "continuesGt" : "continuesNoGt";
    const checkPos = getAfterCloseParenCheckPos(text, i, tracker, wsCache, closeBracketCache, apc);
    if (checkPos !== -1) {
      let hasRem;
      if (apc.version === tracker.version && i >= apc.start && i <= apc.chainEnd && apc[contKey] !== -1) {
        hasRem = apc[contKey] === 1;
      } else {
        hasRem = hasRemainingConsoleSetBoundary(
          text,
          checkPos,
          tracker,
          wsCache,
          closeBracketCache,
          hintCache,
          inUnclosedAngle,
          true,
        );
        if (apc.version === tracker.version && i >= apc.start && i <= apc.chainEnd) {
          apc[contKey] = hasRem ? 1 : 0;
        }
      }
      if (hasRem) return false;
    }
    return true;
  }

  if (ch === "&") {
    const afterAmp = getNextNonWs(text, i + 1, wsCache);
    return isAssignKeyAt(text, afterAmp);
  }

  return false;
}

// 判定 CONSOLE_SET 模式下遇水平空白时是否允许断开（若后方存在剩余调用边界且非下一个 key= 则继续消费）
function shouldBreakOnConsoleSetWs(text, i, tracker, wsCache, closeBracketCache, hintCache) {
  const afterWs = getNextNonWs(text, i, wsCache);
  if (
    afterWs >= text.length ||
    text[afterWs] === "\r" ||
    text[afterWs] === "\n" ||
    isOuterCloseQuoteAt(text, afterWs, 0, tracker, wsCache)
  ) {
    return true;
  }
  if (isAssignKeyAt(text, afterWs)) return true;
  return !hasRemainingConsoleSetBoundary(text, afterWs, tracker, wsCache, closeBracketCache, hintCache, false, false);
}

// 若当前位置存在完整的配对引号片段（且无前序未闭合引号、不跨行/不触发外层闭合引号），返回其闭合结束下标，否则返 -1
function matchClosedQuotedEnd(text, pos, trailingBs, tracker, wsCache, unclosedMask) {
  if (unclosedMask.value !== 0) return -1;
  const ch = text[pos];
  let kindBit = 0;
  if (ch === '"' && trailingBs % 2 === 0) kindBit = 1;
  else if (ch === "'" && trailingBs % 2 === 0) kindBit = 2;
  else if (ch === "\\" && trailingBs % 2 === 0 && pos + 1 < text.length) {
    if (text[pos + 1] === '"') kindBit = 4;
    else if (text[pos + 1] === "'") kindBit = 8;
  }
  if (!kindBit) return -1;

  QUOTED_STICKY_RE.lastIndex = pos;
  const qm = QUOTED_STICKY_RE.exec(text);
  if (qm) {
    const closeStr = qm[2] || qm[4] || qm[6] || qm[8] || qm[10] || qm[12] || "";
    if (closeStr) {
      const endPos = pos + qm[0].length;
      const closeStart = endPos - closeStr.length;
      const closeBs = closeStr.length - 1;
      if (!isOuterCloseQuoteAt(text, closeStart, closeBs, tracker, wsCache)) {
        return endPos;
      }
    }
  } else {
    // 识别成对空引号，避免误触发未闭合标记
    if (kindBit === 1 && pos + 1 < text.length && text[pos + 1] === '"') {
      if (!isOuterCloseQuoteAt(text, pos + 1, 0, tracker, wsCache)) return pos + 2;
    } else if (kindBit === 2 && pos + 1 < text.length && text[pos + 1] === "'") {
      if (!isOuterCloseQuoteAt(text, pos + 1, 0, tracker, wsCache)) return pos + 2;
    } else if (kindBit === 4 && text.startsWith('\\"', pos + 2)) {
      if (!isOuterCloseQuoteAt(text, pos + 2, 0, tracker, wsCache)) return pos + 4;
    } else if (kindBit === 8 && text.startsWith("\\'", pos + 2)) {
      if (!isOuterCloseQuoteAt(text, pos + 2, 0, tracker, wsCache)) return pos + 4;
    }
  }
  unclosedMask.value |= kindBit;
  return -1;
}

// 判定其余规则的硬边界（换行、外层闭合引号，以及 QUERY_SECRET 专属的 & 与 #）
function isHardBoundary(text, i, trailingBs, ruleType, tracker, wsCache) {
  if (i >= text.length) return true;
  const ch = text[i];
  if (ch === "\r" || ch === "\n") return true;
  if (ruleType === "QUERY_SECRET" && (ch === "&" || ch === "#")) return true;
  return isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache);
}

// 单层纯尖括号 <secret> 提取内文计算指纹，多层嵌套或未闭合尖括号保留原始片段计算指纹
function maskAngleToken(raw) {
  if (raw.length > 2 && raw[0] === "<" && raw[raw.length - 1] === ">") {
    const inner = raw.slice(1, -1);
    if (!inner.includes("<") && !inner.includes(">")) {
      return REDACTED_VALUE_RE.test(raw) ? raw : mask(inner);
    }
  }
  return REDACTED_VALUE_RE.test(raw) ? raw : mask(raw);
}

// 线性扫描以 < 开头的值：优先放行合法完整指纹，其次全量捕获伪造/未闭合 <+redacted:，最后平衡深度消费尖括号
function scanAngleValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache) {
  REDACTED_TAG_STICKY_RE.lastIndex = pos;
  const validMatch = REDACTED_TAG_STICKY_RE.exec(text);
  if (validMatch) {
    const validEnd = pos + validMatch[0].length;
    if (isSafeAfterValidTag(text, validEnd, ruleType, tracker, wsCache, closeBracketCache, hintCache)) {
      return { skipTo: validEnd };
    }
  }

  FORGED_REDACTED_STICKY_RE.lastIndex = pos;
  const isForged = FORGED_REDACTED_STICKY_RE.test(text);
  const hasOuterQuote = !tracker.isEmpty();

  if (isForged) {
    let i = pos;
    let parenDepth = 0;
    let trailingBs = 0;
    while (i < text.length) {
      const c = text[i];
      if (ruleType === "CONSOLE_SET") {
        if (
          isConsoleSetBoundary(text, i, trailingBs, tracker, wsCache, parenDepth, true, closeBracketCache, hintCache)
        ) {
          break;
        }
        if (c === "(") parenDepth++;
        else if (c === ")" && parenDepth > 0) parenDepth--;
      } else {
        if (c === "\r" || c === "\n") break;
        if (ruleType === "QUERY_SECRET" && (c === "&" || c === "#")) break;
        if (hasOuterQuote && isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache)) break;
      }
      trailingBs = c === "\\" ? trailingBs + 1 : 0;
      i++;
    }
    return { endPos: i, replacement: mask(text.slice(pos, i)) };
  }

  let ltCount = 0;
  while (pos + ltCount < text.length && text[pos + ltCount] === "<") ltCount++;
  let gtCount = 0;
  while (pos + ltCount + gtCount < text.length && text[pos + ltCount + gtCount] === ">") gtCount++;
  let isForgedEmptyAngle = false;
  if (ltCount >= 1 && ltCount === gtCount) {
    const emptyIdx = pos + ltCount + gtCount;
    if (emptyIdx < text.length) {
      const ech = text[emptyIdx];
      if (",;)]}".includes(ech)) {
        isForgedEmptyAngle = true;
      } else if (ech === " " || ech === "\t") {
        const afterEmptyWs = getNextNonWs(text, emptyIdx, wsCache);
        if (
          afterEmptyWs < text.length &&
          (ruleType === "BEARER_CONTEXT" ||
            ruleType === "CONSOLE_SET" ||
            "\"'\\(<,;)]}".includes(text[afterEmptyWs]))
        ) {
          isForgedEmptyAngle = true;
        }
      }
    }
  }

  let isForgedPureNumAngle = false;
  if (
    !isForgedEmptyAngle &&
    (ruleType === "BEARER_STANDALONE" || ruleType === "BEARER_CONTEXT") &&
    pos + 1 < text.length
  ) {
    const afterAngleWs = getNextNonWs(text, pos + 1, wsCache);
    if (afterAngleWs > pos + 1 && afterAngleWs < text.length && isDigit(text[afterAngleWs])) {
      let numEnd = afterAngleWs;
      while (numEnd < text.length && isDigit(text[numEnd])) numEnd++;
      const afterNumWs = getNextNonWs(text, numEnd, wsCache);
      if (afterNumWs < text.length && "&|,;)]}".includes(text[afterNumWs])) {
        isForgedPureNumAngle = true;
      }
    }
  }

  let i = pos;
  let angleDepth = 0;
  let parenDepth = 0;
  let trailingBs = 0;
  const unclosedMask = { value: 0 };

  while (i < text.length) {
    const ch = text[i];
    const inUnclosedAngle = angleDepth > 0;
    if (ruleType === "CONSOLE_SET") {
      if (
        isConsoleSetBoundary(
          text,
          i,
          trailingBs,
          tracker,
          wsCache,
          parenDepth,
          inUnclosedAngle,
          closeBracketCache,
          hintCache,
        )
      ) {
        break;
      }
    } else {
      if (ch === "\r" || ch === "\n") break;
      if (ruleType === "QUERY_SECRET" && (ch === "&" || ch === "#")) break;
      if (hasOuterQuote && isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache)) break;
    }

    if (ruleType === "CONSOLE_SET" && parenDepth === 0 && ch === ")") {
      const apc = hintCache.afterParen;
      const contKey = inUnclosedAngle ? "continuesGt" : "continuesNoGt";
      if (apc.version === tracker.version && apc[contKey] === 1 && i >= apc.start && i <= apc.chainEnd) {
        trailingBs = 0;
        i = apc.chainEnd + 1;
        continue;
      }
      if (inUnclosedAngle && i + 1 >= closeBracketCache.start && i + 1 < closeBracketCache.end) {
        // 当前闭括号与紧邻后续连续 )]} 同属一条边界判定且已确认未到终结边界，直接快进至连续闭括号末端
        trailingBs = 0;
        i = closeBracketCache.end;
        continue;
      }
    }

    if (ruleType !== "QUERY_SECRET" && i > pos && (ch === '"' || ch === "'" || ch === "\\")) {
      const qEnd = matchClosedQuotedEnd(text, i, trailingBs, tracker, wsCache, unclosedMask);
      if (qEnd > i) {
        trailingBs = 0;
        i = qEnd;
        continue;
      }
    }

    if (unclosedMask.value === 0 && angleDepth === 0 && i > pos && !isForgedEmptyAngle && !isForgedPureNumAngle) {
      // 平衡闭合后与 <+redacted: 统一：仅在水平空白（且非 CONSOLE_SET 残余调用内部）或真实结构边界停止
      if (ch === " " || ch === "\t") {
        if (ruleType !== "CONSOLE_SET" || shouldBreakOnConsoleSetWs(text, i, tracker, wsCache, closeBracketCache, hintCache)) {
          break;
        }
      } else if (ruleType !== "CONSOLE_SET" && ruleType !== "QUERY_SECRET") {
        if (",;)}]".includes(ch) && isPunctuationBoundaryAt(text, i, tracker, wsCache, closeBracketCache)) break;
      }
    }

    if (ch === "<") {
      angleDepth++;
    } else if (ch === ">") {
      if (angleDepth > 0) angleDepth--;
    } else if (ruleType === "CONSOLE_SET") {
      if (ch === "(") parenDepth++;
      else if (ch === ")" && parenDepth > 0) parenDepth--;
    }

    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    i++;
  }

  const raw = text.slice(pos, i);
  return { endPos: i, replacement: maskAngleToken(raw) };
}

// 检测以比较运算符接闭合结构符的序列之后是否仍存在凭据词元或闭合 >，均摊 O(1)
function hasAngleGtOrWordAhead(text, from, tracker, wsCache, closeBracketCache, angleAheadCache) {
  let nonWs = getNextNonWs(text, from, wsCache);
  if (nonWs < text.length && ")]}".includes(text[nonWs])) {
    nonWs = getNextNonWs(text, skipCloseBrackets(text, nonWs, closeBracketCache), wsCache);
  }
  if (nonWs < text.length) {
    const ch = text[nonWs];
    if (ch !== "\r" && ch !== "\n" && !isOuterCloseQuoteAt(text, nonWs, 0, tracker, wsCache)) {
      if (ch === "," || ch === ";") {
        const afterSep = getNextNonWs(text, nonWs + 1, wsCache);
        if (
          afterSep < text.length &&
          text[afterSep] !== "\r" &&
          text[afterSep] !== "\n" &&
          !isOuterCloseQuoteAt(text, afterSep, 0, tracker, wsCache)
        ) {
          return true;
        }
      } else {
        return true;
      }
    }
  }
  if (from >= angleAheadCache.start && from <= angleAheadCache.end) return angleAheadCache.hasGt;
  let j = from;
  let trailingBs = 0;
  while (j < text.length) {
    const ch = text[j];
    if (ch === "\r" || ch === "\n" || isOuterCloseQuoteAt(text, j, trailingBs, tracker, wsCache)) {
      angleAheadCache.start = from;
      angleAheadCache.end = j;
      angleAheadCache.hasGt = false;
      return false;
    }
    if (ch === ">") {
      angleAheadCache.start = from;
      angleAheadCache.end = j;
      angleAheadCache.hasGt = true;
      return true;
    }
    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    j++;
  }
  angleAheadCache.start = from;
  angleAheadCache.end = text.length;
  angleAheadCache.hasGt = false;
  return false;
}

// 零分配判定标识符切片是否包含凭据特征（含大写/数字/_/. 或长度 >= 12，与 STANDALONE_TOKEN_STICKY_RE 严格等价）
function isIdentCredentialLike(text, start, end) {
  if (end - start >= 12) return true;
  for (let p = start; p < end; p++) {
    const c = text[p];
    if ((c >= "A" && c <= "Z") || (c >= "0" && c <= "9") || c === "_" || c === ".") return true;
  }
  return false;
}

// 物理隔离的纯数字分隔符分支：识别 Bearer < 0; ... 之后是否隐藏非比较凭据、伪闭合 > 或未闭合 <，绝不污染 closedAngleCache
function hasPureNumAngleSecret(text, scanStart, tracker, wsCache, closeBracketCache, pureNumCache) {
  const hasOuterQuote = !tracker.isEmpty();
  let nextPos = getNextNonWs(text, scanStart, wsCache);
  if (nextPos < text.length && ")]}".includes(text[nextPos])) {
    nextPos = getNextNonWs(text, skipCloseBrackets(text, nextPos, closeBracketCache), wsCache);
  }
  if (nextPos < text.length && (text[nextPos] === "," || text[nextPos] === ";")) {
    nextPos = getNextNonWs(text, nextPos + 1, wsCache);
  }
  if (nextPos >= text.length || text[nextPos] === "\r" || text[nextPos] === "\n") return false;
  if (hasOuterQuote && isOuterCloseQuoteAt(text, nextPos, 0, tracker, wsCache)) return false;

  const firstCh = text[nextPos];
  if (
    (firstCh === "&" || firstCh === "|") &&
    nextPos + 1 < text.length &&
    text[nextPos + 1] === firstCh
  ) {
    const afterLogic = getNextNonWs(text, nextPos + 2, wsCache);
    if (afterLogic < text.length && text[afterLogic] === "<") return true;
    return false;
  }
  if (firstCh === "<") return true;
  if (firstCh === ">") {
    const afterGt = getNextNonWs(text, nextPos + 1, wsCache);
    if (
      afterGt < text.length &&
      text[afterGt] !== "\r" &&
      text[afterGt] !== "\n" &&
      !(hasOuterQuote && isOuterCloseQuoteAt(text, afterGt, 0, tracker, wsCache))
    ) {
      return true;
    }
  }

  BEARER_HEAD_AT_RE.lastIndex = nextPos;
  if (BEARER_HEAD_AT_RE.test(text)) return false;
  if (isAssignKeyAt(text, nextPos)) {
    let eqPos = nextPos + 1;
    while (eqPos < text.length && isWordOrDot(text[eqPos])) eqPos++;
    if (eqPos + 1 >= text.length || text[eqPos + 1] !== "=") return false;
  }

  if ((firstCh === '"' || firstCh === "'") && nextPos + 1 < text.length) {
    BEARER_HEAD_AT_RE.lastIndex = nextPos + 1;
    if (BEARER_HEAD_AT_RE.test(text)) return false;
  }

  let scanStartPos = nextPos;
  TOKEN_OR_IDENT_RE.lastIndex = nextPos;
  const identMatch = TOKEN_OR_IDENT_RE.exec(text);
  if (identMatch) {
    const identEnd = nextPos + identMatch[0].length;
    const leftIsCred = isIdentCredentialLike(text, nextPos, identEnd);
    const afterIdent = getNextNonWs(text, identEnd, wsCache);
    AFTER_NUM_COMPARE_RE.lastIndex = afterIdent;
    const cmpMatch = AFTER_NUM_COMPARE_RE.exec(text);
    if (cmpMatch) {
      const opStr = cmpMatch[0];
      const cmpEnd = afterIdent + opStr.length;
      if (leftIsCred) return true;
      if (opStr === ">" && afterIdent === identEnd) return true;

      const hasRightWs = cmpEnd < text.length && (text[cmpEnd] === " " || text[cmpEnd] === "\t");
      if (opStr.length === 2 || hasRightWs) {
        const afterCmpWs = getNextNonWs(text, cmpEnd, wsCache);
        if (
          afterCmpWs < text.length &&
          text[afterCmpWs] !== "\r" &&
          text[afterCmpWs] !== "\n" &&
          !(hasOuterQuote && isOuterCloseQuoteAt(text, afterCmpWs, 0, tracker, wsCache))
        ) {
          const rch = text[afterCmpWs];
          if (rch === "<" || rch === ">") return true;
          BEARER_HEAD_AT_RE.lastIndex = afterCmpWs;
          const nextIsBearer = BEARER_HEAD_AT_RE.test(text);
          if (!nextIsBearer && (isDigit(rch) || isWordStart(rch))) {
            let rhsEnd = afterCmpWs;
            if (isDigit(rch)) {
              while (rhsEnd < text.length && isDigit(text[rhsEnd])) rhsEnd++;
              if (rhsEnd < text.length && isWordStart(text[rhsEnd])) return true;
            } else {
              TOKEN_OR_IDENT_RE.lastIndex = afterCmpWs;
              const rhsMatch = TOKEN_OR_IDENT_RE.exec(text);
              rhsEnd = rhsMatch ? afterCmpWs + rhsMatch[0].length : afterCmpWs;
              if (rhsEnd > afterCmpWs && isIdentCredentialLike(text, afterCmpWs, rhsEnd)) {
                return true;
              }
            }
            if (rhsEnd < text.length && (text[rhsEnd] === "<" || text[rhsEnd] === ">")) {
              return true;
            }
            const afterRhsWs = getNextNonWs(text, rhsEnd, wsCache);
            if (afterRhsWs < text.length && (text[afterRhsWs] === "<" || text[afterRhsWs] === ">")) {
              return true;
            }
            if (
              rhsEnd >= text.length ||
              " \t\r\n,;)]}&|".includes(text[rhsEnd]) ||
              (hasOuterQuote && isOuterCloseQuoteAt(text, rhsEnd, 0, tracker, wsCache))
            ) {
              scanStartPos = rhsEnd;
            }
          }
        }
      }
    } else if (leftIsCred) {
      return true;
    } else {
      STANDALONE_TOKEN_STICKY_RE.lastIndex = nextPos;
      if (STANDALONE_TOKEN_STICKY_RE.test(text)) return true;
    }
  }

  const hasPriorWord = scanStartPos > nextPos;
  const ver = tracker.version;
  if (pureNumCache.trackerVersion === ver && scanStartPos >= pureNumCache.start && scanStartPos <= pureNumCache.end) {
    if (!pureNumCache.hasGt) {
      return pureNumCache.lastLtPos >= scanStartPos && (hasPriorWord || pureNumCache.lastWordPos >= scanStartPos);
    }
    if (!pureNumCache.hasInnerLt) {
      return hasPriorWord || pureNumCache.lastWordPos >= scanStartPos || pureNumCache.hasGtTail;
    }
  }

  let j = scanStartPos;
  let trailingBs = 0;
  let depth = 1;
  let lastWordPos = -1;
  let lastLtPos = -1;
  while (j < text.length) {
    const ch = text[j];
    if (ch === "\r" || ch === "\n" || (hasOuterQuote && isOuterCloseQuoteAt(text, j, trailingBs, tracker, wsCache))) {
      pureNumCache.trackerVersion = ver;
      pureNumCache.start = scanStartPos;
      pureNumCache.end = j;
      pureNumCache.hasGt = false;
      pureNumCache.hasGtTail = false;
      pureNumCache.lastWordPos = lastWordPos;
      pureNumCache.lastLtPos = lastLtPos;
      pureNumCache.hasInnerLt = lastLtPos >= scanStartPos;
      return lastLtPos >= scanStartPos && (hasPriorWord || lastWordPos >= scanStartPos);
    }
    if ((ch === "&" || ch === "|") && j + 1 < text.length && text[j + 1] === ch) {
      const afterLogic = getNextNonWs(text, j + 2, wsCache);
      if (afterLogic < text.length && text[afterLogic] === "<") {
        return true;
      }
      pureNumCache.trackerVersion = ver;
      pureNumCache.start = scanStartPos;
      pureNumCache.end = j;
      pureNumCache.hasGt = false;
      pureNumCache.hasGtTail = false;
      pureNumCache.lastWordPos = lastWordPos;
      pureNumCache.lastLtPos = lastLtPos;
      pureNumCache.hasInnerLt = lastLtPos >= scanStartPos;
      return lastLtPos >= scanStartPos && (hasPriorWord || lastWordPos >= scanStartPos);
    }
    if (
      depth === 1 &&
      lastLtPos < scanStartPos &&
      (ch === "B" || ch === "b") &&
      (j === 0 || (!isWordStart(text[j - 1]) && !isDigit(text[j - 1])))
    ) {
      BEARER_HEAD_AT_RE.lastIndex = j;
      if (BEARER_HEAD_AT_RE.test(text)) {
        pureNumCache.trackerVersion = ver;
        pureNumCache.start = scanStartPos;
        pureNumCache.end = j;
        pureNumCache.hasGt = false;
        pureNumCache.hasGtTail = false;
        pureNumCache.lastWordPos = lastWordPos;
        pureNumCache.lastLtPos = lastLtPos;
        pureNumCache.hasInnerLt = false;
        return false;
      }
    }
    if (ch === "<") {
      depth++;
      lastLtPos = j;
    } else if (ch === ">") {
      depth--;
      if (depth === 0) {
        const afterGt = getNextNonWs(text, j + 1, wsCache);
        const hasGtTail =
          afterGt < text.length &&
          text[afterGt] !== "\r" &&
          text[afterGt] !== "\n" &&
          !(hasOuterQuote && isOuterCloseQuoteAt(text, afterGt, 0, tracker, wsCache));
        pureNumCache.trackerVersion = ver;
        pureNumCache.start = scanStartPos;
        pureNumCache.end = j;
        pureNumCache.hasGt = true;
        pureNumCache.hasGtTail = hasGtTail;
        pureNumCache.lastWordPos = lastWordPos;
        pureNumCache.lastLtPos = lastLtPos;
        pureNumCache.hasInnerLt = lastLtPos >= scanStartPos;
        return hasPriorWord || lastWordPos >= scanStartPos || hasGtTail;
      }
    } else if (isAsciiLetter(ch) || ch === "_") {
      lastWordPos = j;
    }
    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    j++;
  }

  pureNumCache.trackerVersion = ver;
  pureNumCache.start = scanStartPos;
  pureNumCache.end = text.length;
  pureNumCache.hasGt = false;
  pureNumCache.hasGtTail = false;
  pureNumCache.lastWordPos = lastWordPos;
  pureNumCache.lastLtPos = lastLtPos;
  pureNumCache.hasInnerLt = lastLtPos >= scanStartPos;
  return lastLtPos >= scanStartPos && (hasPriorWord || lastWordPos >= scanStartPos);
}

// 检测 < 后接水平空白时是否形成完整 <...> 闭合或嵌套 < 结构且包含非纯数字/运算符的令牌字符，均摊 O(1)
function hasClosedAngleWithWord(text, from, tracker, wsCache, closeBracketCache, closedAngleCache, pureNumCache) {
  const afterWs = getNextNonWs(text, from, wsCache);
  if (afterWs >= text.length) return false;
  const firstCh = text[afterWs];
  const hasOuterQuote = !tracker.isEmpty();
  if (firstCh === "\r" || firstCh === "\n" || (hasOuterQuote && isOuterCloseQuoteAt(text, afterWs, 0, tracker, wsCache))) {
    return false;
  }

  if (firstCh >= "0" && firstCh <= "9") {
    let k = afterWs;
    while (k < text.length && text[k] >= "0" && text[k] <= "9") k++;
    if (k < text.length && " \t\r\n&|,;)]}".includes(text[k])) {
      const afterNumWs = getNextNonWs(text, k, wsCache);
      if (
        afterNumWs >= text.length ||
        text[afterNumWs] === "\r" ||
        text[afterNumWs] === "\n" ||
        (hasOuterQuote && isOuterCloseQuoteAt(text, afterNumWs, 0, tracker, wsCache))
      ) {
        return false;
      }
      if (text[afterNumWs] === "&" || text[afterNumWs] === "|") {
        if (afterNumWs + 1 < text.length && text[afterNumWs + 1] === text[afterNumWs]) {
          const afterLogic = getNextNonWs(text, afterNumWs + 2, wsCache);
          if (afterLogic < text.length && text[afterLogic] === "<") {
            return true;
          }
        }
        return false;
      }
      if (",;)]}".includes(text[afterNumWs])) {
        return hasPureNumAngleSecret(text, afterNumWs + 1, tracker, wsCache, closeBracketCache, pureNumCache);
      }
    }
  }

  const ver = tracker.version;
  if (closedAngleCache.trackerVersion === ver && afterWs >= closedAngleCache.start && afterWs <= closedAngleCache.end) {
    if (!closedAngleCache.hasGt) {
      return closedAngleCache.lastLtPos >= afterWs && closedAngleCache.lastWordPos >= afterWs;
    }
    if (!closedAngleCache.hasInnerLt) {
      return closedAngleCache.lastWordPos >= afterWs;
    }
  }

  let j = afterWs;
  let trailingBs = 0;
  let depth = 1;
  let lastWordPos = -1;
  let lastLtPos = -1;
  while (j < text.length) {
    const ch = text[j];
    if (ch === "\r" || ch === "\n" || (hasOuterQuote && isOuterCloseQuoteAt(text, j, trailingBs, tracker, wsCache))) {
      closedAngleCache.trackerVersion = ver;
      closedAngleCache.start = afterWs;
      closedAngleCache.end = j;
      closedAngleCache.hasGt = false;
      closedAngleCache.lastWordPos = lastWordPos;
      closedAngleCache.lastLtPos = lastLtPos;
      closedAngleCache.hasInnerLt = lastLtPos >= afterWs;
      return lastLtPos >= afterWs && lastWordPos >= afterWs;
    }
    if (ch === "<") {
      depth++;
      lastLtPos = j;
    } else if (ch === ">") {
      depth--;
      if (depth === 0) {
        closedAngleCache.trackerVersion = ver;
        closedAngleCache.start = afterWs;
        closedAngleCache.end = j;
        closedAngleCache.hasGt = true;
        closedAngleCache.lastWordPos = lastWordPos;
        closedAngleCache.lastLtPos = lastLtPos;
        closedAngleCache.hasInnerLt = lastLtPos >= afterWs;
        return lastWordPos >= afterWs;
      }
    } else if (isAsciiLetter(ch) || ch === "_") {
      lastWordPos = j;
    }
    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    j++;
  }

  closedAngleCache.trackerVersion = ver;
  closedAngleCache.start = afterWs;
  closedAngleCache.end = text.length;
  closedAngleCache.hasGt = false;
  closedAngleCache.lastWordPos = lastWordPos;
  closedAngleCache.lastLtPos = lastLtPos;
  closedAngleCache.hasInnerLt = lastLtPos >= afterWs;
  return lastLtPos >= afterWs && lastWordPos >= afterWs;
}

// 严格判定 BEARER_STANDALONE 起始处的比较表达式（如 Bearer > 0、Bearer <= 1、(Bearer <= 1)），返回运算符长度或 0
function isCompareOperatorAt(
  text,
  pos,
  tracker,
  wsCache,
  closeBracketCache,
  angleAheadCache,
  closedAngleCache,
  pureNumCache,
) {
  COMPARE_OP_STICKY_RE.lastIndex = pos;
  const cmp = COMPARE_OP_STICKY_RE.exec(text);
  if (!cmp) return 0;
  const op = cmp[0];
  const afterOp = pos + op.length;
  if (afterOp >= text.length) return op.length;
  const next = text[afterOp];
  if (next === " " || next === "\t") {
    const afterWs = getNextNonWs(text, afterOp, wsCache);
    if (afterWs < text.length && "\"'\\(<,;)]}".includes(text[afterWs])) return 0;
    if (op === "<" && hasClosedAngleWithWord(text, afterOp, tracker, wsCache, closeBracketCache, closedAngleCache, pureNumCache)) {
      return 0;
    }
    return op.length;
  }
  if (next === "\r" || next === "\n") return op.length;
  if (isOuterCloseQuoteAt(text, afterOp, 0, tracker, wsCache)) return op.length;
  if (")]}".includes(next)) {
    const afterDelim = afterOp + 1;
    let delimOk = false;
    if (afterDelim >= text.length || "\r\n \t".includes(text[afterDelim])) {
      delimOk = true;
    } else if (isOuterCloseQuoteAt(text, afterDelim, 0, tracker, wsCache)) {
      delimOk = true;
    } else if (")]}".includes(text[afterDelim])) {
      const afterClose = skipCloseBrackets(text, afterDelim, closeBracketCache);
      delimOk =
        afterClose >= text.length ||
        "\r\n \t".includes(text[afterClose]) ||
        isOuterCloseQuoteAt(text, afterClose, 0, tracker, wsCache);
    }
    if (!delimOk) return 0;
    if (hasAngleGtOrWordAhead(text, afterDelim, tracker, wsCache, closeBracketCache, angleAheadCache)) return 0;
    return op.length;
  }
  return 0;
}

// 对非合法比较符的 > 起始凭据（含连续 >>/>=>、伪比较符后缀如 >; / >) 与 CONSOLE_SET、括号/引号/尖括号结构）采用线性边界扫描
function scanGtValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache) {
  let opEnd = pos;
  let gtCount = 0;
  while (opEnd < text.length && (text[opEnd] === ">" || text[opEnd] === "=")) {
    if (text[opEnd] === ">") gtCount++;
    opEnd++;
  }
  const hasMultiGt = gtCount >= 2 || opEnd - pos >= 2;
  const afterWs = getNextNonWs(text, opEnd, wsCache);
  const hasTrailingWs = afterWs > opEnd;
  const isForgedCompareTail = afterWs < text.length && ",;)]}".includes(text[afterWs]);

  let leadingWsEnd = -1;
  if (
    !isForgedCompareTail &&
    hasTrailingWs &&
    (hasMultiGt ||
      ruleType === "CONSOLE_SET" ||
      ruleType === "BEARER_CONTEXT" ||
      (afterWs < text.length && "\"'\\(<".includes(text[afterWs])))
  ) {
    leadingWsEnd = afterWs;
  }

  const hasOuterQuote = !tracker.isEmpty();
  let i = pos;
  let parenDepth = 0;
  let angleDepth = 0;
  let trailingBs = 0;
  const unclosedMask = { value: 0 };

  while (i < text.length) {
    const ch = text[i];
    if (ruleType === "CONSOLE_SET") {
      if (
        isConsoleSetBoundary(
          text,
          i,
          trailingBs,
          tracker,
          wsCache,
          parenDepth,
          angleDepth > 0,
          closeBracketCache,
          hintCache,
        )
      ) {
        break;
      }
    } else {
      if (ch === "\r" || ch === "\n") break;
      if (ruleType === "QUERY_SECRET" && (ch === "&" || ch === "#")) break;
      if (hasOuterQuote && isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache)) break;
    }

    if (i >= opEnd && (ch === '"' || ch === "'" || ch === "\\")) {
      const qEnd = matchClosedQuotedEnd(text, i, trailingBs, tracker, wsCache, unclosedMask);
      if (qEnd > i) {
        trailingBs = 0;
        i = qEnd;
        continue;
      }
    }

    if (
      !isForgedCompareTail &&
      unclosedMask.value === 0 &&
      i >= leadingWsEnd &&
      parenDepth === 0 &&
      angleDepth === 0 &&
      i > pos
    ) {
      if (ch === " " || ch === "\t") {
        if (ruleType !== "CONSOLE_SET" || shouldBreakOnConsoleSetWs(text, i, tracker, wsCache, closeBracketCache, hintCache)) {
          break;
        }
      } else if (ruleType !== "CONSOLE_SET" && ",;)]}".includes(ch) && isPunctuationBoundaryAt(text, i, tracker, wsCache, closeBracketCache)) {
        break;
      }
    }

    if (ch === "(") parenDepth++;
    else if (ch === ")" && parenDepth > 0) parenDepth--;
    else if (i >= opEnd) {
      if (ch === "<") angleDepth++;
      else if (ch === ">" && angleDepth > 0) angleDepth--;
    }
    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    i++;
  }
  return { endPos: i, replacement: mask(text.slice(pos, i)) };
}

// 判定独立 Bearer 括号内容是否为无凭据特征的自然语言注释（如 Bearer (optional)）
function isStandaloneProseParen(val) {
  if (val.length < 2 || val[0] !== "(" || val[val.length - 1] !== ")") return false;
  const inner = val.slice(1, -1);
  if (!inner) return true;
  if (inner.length >= 12) return false;
  if (!STANDALONE_PROSE_PAREN_RE.test(inner)) return false;
  return !STANDALONE_SENSITIVE_WORD_RE.test(inner);
}

// 按各上下文合法结构边界线性扫描普通无引号及 \ / ( / 引号起始凭据值，并支持尖括号深度与引号闭合粘连后缀续扫
function scanBoundedValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache, startIdx = pos) {
  const hasOuterQuote = !tracker.isEmpty();
  let i = startIdx;
  let parenDepth = 0;
  let angleDepth = 0;
  let trailingBs = 0;
  const unclosedMask = { value: 0 };

  while (i < text.length) {
    const ch = text[i];
    const inUnclosedAngle = angleDepth > 0;
    if (ruleType === "CONSOLE_SET") {
      if (
        isConsoleSetBoundary(
          text,
          i,
          trailingBs,
          tracker,
          wsCache,
          parenDepth,
          inUnclosedAngle,
          closeBracketCache,
          hintCache,
        )
      ) {
        break;
      }
    } else {
      if (ch === "\r" || ch === "\n") break;
      if (ruleType === "QUERY_SECRET" && (ch === "&" || ch === "#")) break;
      if (hasOuterQuote && isOuterCloseQuoteAt(text, i, trailingBs, tracker, wsCache)) break;
    }

    if (ruleType === "CONSOLE_SET" && parenDepth === 0 && ch === ")") {
      const apc = hintCache.afterParen;
      const contKey = inUnclosedAngle ? "continuesGt" : "continuesNoGt";
      if (apc.version === tracker.version && apc[contKey] === 1 && i >= apc.start && i <= apc.chainEnd) {
        trailingBs = 0;
        i = apc.chainEnd + 1;
        continue;
      }
    }

    if (ruleType !== "QUERY_SECRET" && i > pos && (ch === '"' || ch === "'" || ch === "\\")) {
      const qEnd = matchClosedQuotedEnd(text, i, trailingBs, tracker, wsCache, unclosedMask);
      if (qEnd > i) {
        trailingBs = 0;
        i = qEnd;
        continue;
      }
    }

    if (ruleType === "QUERY_SECRET") {
      if (ch === " " || ch === "\t") break;
    } else if (unclosedMask.value === 0 && parenDepth === 0 && angleDepth === 0 && i > pos) {
      if (ch === " " || ch === "\t") {
        if (ruleType !== "CONSOLE_SET" || shouldBreakOnConsoleSetWs(text, i, tracker, wsCache, closeBracketCache, hintCache)) {
          break;
        }
      } else if (ruleType !== "CONSOLE_SET" && ",;)]}".includes(ch) && isPunctuationBoundaryAt(text, i, tracker, wsCache, closeBracketCache)) {
        break;
      }
    }

    if (ruleType !== "QUERY_SECRET") {
      if (ch === "(") parenDepth++;
      else if (ch === ")" && parenDepth > 0) parenDepth--;
      else if (ch === "<") angleDepth++;
      else if (ch === ">" && angleDepth > 0) angleDepth--;
    }
    trailingBs = ch === "\\" ? trailingBs + 1 : 0;
    i++;
  }

  return i;
}

const RAW_B3_DQ = `${"\\".repeat(3)}"`;
const RAW_B3_SQ = `${"\\".repeat(3)}'`;

// 判定引号闭合凭据之后是否到达当前规则的合法安全定界符，防止闭引号后粘连明文后缀泄露
function isSafeAfterQuotedValue(text, endPos, ruleType, closeStr, tracker, wsCache, closeBracketCache, hintCache) {
  if (endPos >= text.length) return true;
  const ch = text[endPos];
  if (ch === "\r" || ch === "\n") return true;
  if (ch === " " || ch === "\t") {
    if (ruleType !== "CONSOLE_SET") return true;
    const afterWs = getNextNonWs(text, endPos, wsCache);
    if (isConsoleSetBoundary(text, afterWs, 0, tracker, wsCache, 0, false, closeBracketCache, hintCache)) {
      return true;
    }
    return shouldBreakOnConsoleSetWs(text, endPos, tracker, wsCache, closeBracketCache, hintCache);
  }
  if (isOuterCloseQuoteAt(text, endPos, 0, tracker, wsCache)) return true;
  if (closeStr === RAW_B3_DQ || closeStr === RAW_B3_SQ) {
    if (text.startsWith(RAW_B3_DQ, endPos) || text.startsWith(RAW_B3_SQ, endPos)) return true;
    if ((ch === "," || ch === "}" || ch === "]") && (text.startsWith(RAW_B3_DQ, endPos + 1) || text.startsWith(RAW_B3_SQ, endPos + 1))) {
      return true;
    }
  }
  if (ruleType === "CONSOLE_SET") {
    return isConsoleSetBoundary(text, endPos, 0, tracker, wsCache, 0, false, closeBracketCache, hintCache);
  }
  if (",;)}]".includes(ch)) return isPunctuationBoundaryAt(text, endPos, tracker, wsCache, closeBracketCache);
  return false;
}

// 从前缀之后解析单个凭据值，支持引号包裹、比较表达式豁免、尖括号扫描与普通凭据词元
function parseCredentialValue(
  text,
  pos,
  ruleType,
  tracker,
  wsCache,
  closeBracketCache,
  hintCache,
  angleAheadCache,
  closedAngleCache,
  pureNumCache,
) {
  const ch = text[pos];

  if (ruleType !== "QUERY_SECRET" && (ch === '"' || ch === "'" || ch === "\\")) {
    QUOTED_STICKY_RE.lastIndex = pos;
    const qm = QUOTED_STICKY_RE.exec(text);
    if (qm) {
      const endPos = pos + qm[0].length;
      const [, edq2, edq2End, esq2, esq2End, edq, edqEnd, esq, esqEnd, dq, dqEnd, sq, sqEnd] = qm;
      const closeStr = edq2End || esq2End || edqEnd || esqEnd || dqEnd || sqEnd || "";
      if (
        closeStr &&
        !isSafeAfterQuotedValue(text, endPos, ruleType, closeStr, tracker, wsCache, closeBracketCache, hintCache)
      ) {
        const fullEnd = scanBoundedValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache, endPos);
        if (fullEnd > pos) {
          return { endPos: fullEnd, replacement: mask(text.slice(pos, fullEnd)) };
        }
      }
      if (edq2 !== undefined) {
        return REDACTED_VALUE_RE.test(edq2)
          ? { skipTo: endPos }
          : { endPos, replacement: '\\\\\\"' + mask(edq2) + edq2End };
      }
      if (esq2 !== undefined) {
        return REDACTED_VALUE_RE.test(esq2)
          ? { skipTo: endPos }
          : { endPos, replacement: "\\\\\\'" + mask(esq2) + esq2End };
      }
      if (edq !== undefined) {
        return REDACTED_VALUE_RE.test(edq)
          ? { skipTo: endPos }
          : { endPos, replacement: '\\"' + mask(edq) + edqEnd };
      }
      if (esq !== undefined) {
        return REDACTED_VALUE_RE.test(esq)
          ? { skipTo: endPos }
          : { endPos, replacement: "\\'" + mask(esq) + esqEnd };
      }
      if (dq !== undefined) {
        return REDACTED_VALUE_RE.test(dq) ? { skipTo: endPos } : { endPos, replacement: '"' + mask(dq) + dqEnd };
      }
      if (sq !== undefined) {
        return REDACTED_VALUE_RE.test(sq) ? { skipTo: endPos } : { endPos, replacement: "'" + mask(sq) + sqEnd };
      }
    }
  }

  if (ruleType === "BEARER_STANDALONE" && (ch === "<" || ch === ">")) {
    const cmpLen = isCompareOperatorAt(
      text,
      pos,
      tracker,
      wsCache,
      closeBracketCache,
      angleAheadCache,
      closedAngleCache,
      pureNumCache,
    );
    if (cmpLen > 0) return { skipTo: pos + cmpLen };
  }

  if (ch === "<") {
    return scanAngleValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache);
  }

  if ((ruleType === "BEARER_STANDALONE" || ruleType === "BEARER_CONTEXT" || ruleType === "CONSOLE_SET") && ch === ">") {
    return scanGtValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache);
  }

  if (ruleType === "BEARER_STANDALONE") {
    if (ch === "\\" || ch === "(" || ch === '"' || ch === "'") {
      const endPos = scanBoundedValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache);
      if (endPos <= pos) return null;
      const val = text.slice(pos, endPos);
      if (REDACTED_VALUE_RE.test(val)) return { skipTo: endPos };
      if (ch === "(" && isStandaloneProseParen(val)) return { skipTo: endPos };
      return { endPos, replacement: mask(val) };
    }
    STANDALONE_TOKEN_STICKY_RE.lastIndex = pos;
    const pm = STANDALONE_TOKEN_STICKY_RE.exec(text);
    if (!pm) return null;
    let endPos = pos + pm[0].length;
    if (endPos < text.length && "<\"'(\\".includes(text[endPos])) {
      endPos = scanBoundedValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache, endPos);
    }
    const val = text.slice(pos, endPos);
    if (REDACTED_VALUE_RE.test(val)) return { skipTo: endPos };
    return { endPos, replacement: mask(val) };
  }

  const endPos = scanBoundedValue(text, pos, ruleType, tracker, wsCache, closeBracketCache, hintCache);
  if (endPos <= pos) return null;
  const val = text.slice(pos, endPos);
  if (REDACTED_VALUE_RE.test(val)) return { skipTo: endPos };
  return { endPos, replacement: mask(val) };
}

// 以单遍严格线性游标对整段文本应用单条凭据脱敏规则
function applyCredentialRule(text, headRe, ruleType) {
  headRe.lastIndex = 0;
  let match;
  let out = "";
  let lastEmit = 0;
  const tracker = createOuterQuoteTracker(text);
  const wsCache = { start: -1, end: -1 };
  const closeBracketCache = { start: -1, end: -1 };
  const hintCache = {
    scopeIndex: {
      version: -1,
      segStart: 0,
      segEnd: 0,
      parentOpen: new Int32Array(0),
      matchClose: new Int32Array(0),
      openStack: [],
      wsNoGtRoot: { start: -1, end: -1, found: false, firstLt: -1 },
      afterNoGtRoot: { start: -1, end: -1, found: false, firstLt: -1 },
      afterGtRoot: { start: -1, end: -1, found: false, firstLt: -1 },
      wsNoGtMap: new Map(),
      afterNoGtMap: new Map(),
      afterGtMap: new Map(),
      angleJump: new Map(),
    },
    afterParen: { version: -1, start: -1, chainEnd: -1, result: -1, continuesNoGt: -1, continuesGt: -1 },
  };
  const angleAheadCache = { start: -1, end: -1, hasGt: false };
  const closedAngleCache = {
    trackerVersion: -1,
    start: -1,
    end: -1,
    lastWordPos: -1,
    lastLtPos: -1,
    hasGt: false,
    hasInnerLt: false,
  };
  const pureNumCache = {
    trackerVersion: -1,
    start: -1,
    end: -1,
    lastWordPos: -1,
    lastLtPos: -1,
    hasGt: false,
    hasGtTail: false,
    hasInnerLt: false,
  };

  while ((match = headRe.exec(text)) !== null) {
    const matchStart = match.index;
    if (matchStart < lastEmit) continue;
    const head = match[0];
    const pos = matchStart + head.length;
    if (pos >= text.length) break;

    tracker.advanceTo(pos);

    const parsed = parseCredentialValue(
      text,
      pos,
      ruleType,
      tracker,
      wsCache,
      closeBracketCache,
      hintCache,
      angleAheadCache,
      closedAngleCache,
      pureNumCache,
    );
    if (!parsed) continue;
    if (parsed.skipTo !== undefined) {
      headRe.lastIndex = parsed.skipTo;
      continue;
    }

    out += text.slice(lastEmit, matchStart) + head + parsed.replacement;
    lastEmit = parsed.endPos;
    headRe.lastIndex = parsed.endPos;
  }

  if (lastEmit === 0) return text;
  return out + text.slice(lastEmit);
}

// 对单段文本执行全量脱敏，并追踪结尾是否存在未闭合敏感 JSON 字符串引号及悬空反斜杠后缀
function redactWithState(text, pendingState = null) {
  if (!text) return { text, openState: pendingState };

  if (pendingState) {
    const { quote, trail = "" } = pendingState;
    const contRe = CONTINUATION_BY_QUOTE[quote];
    const combined = trail + text;
    const match = contRe ? contRe.exec(combined) : null;
    if (match && match[0].length >= trail.length) {
      let consumedInText = match[0].length - trail.length;
      const close = match[2];
      const secretLen = Math.max(0, consumedInText - close.length);
      const closeInText = close.slice(Math.max(0, close.length - consumedInText));
      let secretInText = text.slice(0, secretLen);

      if (!close) {
        const leftover = text.slice(consumedInText);
        if (leftover && /^\\+$/.test(leftover)) {
          secretInText += leftover;
          return {
            text: secretInText ? mask(secretInText) : "",
            openState: { quote, trail: leftover },
          };
        }
        return {
          text: secretInText ? mask(secretInText) : "",
          openState: { quote, trail: "" },
        };
      }

      const maskedHead = (secretInText ? mask(secretInText) : "") + closeInText;
      const rest = text.slice(consumedInText);
      const restResult = redactWithState(rest, null);
      return { text: maskedHead + restResult.text, openState: restResult.openState };
    }
    if (/^\\+$/.test(text)) {
      return { text: mask(text), openState: { quote, trail: trail + text } };
    }
  }

  let openState = null;
  let trimTailLen = 0;
  let result = text.replace(JSON_FIELD, (...args) => {
    const full = args[0];
    const offset = args[args.length - 2];
    const [, h1, v1, e1, h2, v2, e2, h3, v3, e3, h4, v4, e4] = args;
    let head;
    let quote;
    let secret;
    let end;
    if (h1 !== undefined) [head, quote, secret, end] = [h1, '"', v1, e1];
    else if (h2 !== undefined) [head, quote, secret, end] = [h2, "'", v2, e2];
    else if (h3 !== undefined) [head, quote, secret, end] = [h3, '\\"', v3, e3];
    else [head, quote, secret, end] = [h4, "\\'", v4, e4];

    if (!end) {
      const after = text.slice(offset + full.length);
      if (after === "") {
        openState = { quote, trail: "" };
      } else if (/^\\+$/.test(after)) {
        secret += after;
        trimTailLen = after.length;
        openState = { quote, trail: after };
      }
    }
    if (!secret) return full;
    if (end && REDACTED_VALUE_RE.test(secret)) return full;
    return head + quote + mask(secret) + end;
  });

  if (trimTailLen > 0) {
    result = result.slice(0, result.length - trimTailLen);
  }

  result = result
    .replace(CONSOLE_PASS, (all, head, secret) => (REDACTED_VALUE_RE.test(secret) ? all : head + mask(secret)))
    .replace(URL_CREDS, (all, head, secret, tail) =>
      REDACTED_VALUE_RE.test(secret) ? all : head + mask(secret) + tail,
    );

  result = applyCredentialRule(result, QUERY_SECRET_HEAD, "QUERY_SECRET");
  result = applyCredentialRule(result, CONSOLE_SET_HEAD, "CONSOLE_SET");
  result = applyCredentialRule(result, BEARER_CONTEXT_HEAD, "BEARER_CONTEXT");
  result = applyCredentialRule(result, BEARER_STANDALONE_HEAD, "BEARER_STANDALONE");
  result = result.replace(BOTBOD_TOKEN, (secret) => mask(secret));

  return { text: result, openState };
}

// 对输入文本执行全量脱敏，严禁遗留任何明文令牌或密码字符
export function redactText(text) {
  if (!text) return text;
  return redactWithState(text, null).text;
}

// ---- 版本解析与对比 ----

// eslint-disable-next-line no-control-regex
const ANSI = /\x1b\[[0-9;]*[A-Za-z]/g;

export function parseVersionLine(line) {
  const text = line.replace(ANSI, "");
  let m = text.match(/@version (\S+)/);
  if (m) return { version: m[1], source: "answer" };
  m = text.match(/\blink\.app:\s+Version:\s+(\S+)/);
  if (m && m[1] !== "?") return { version: m[1], source: "boot" };
  return null;
}

const VERSION = /^v?(\d+\.\d+\.\d+)(?:\+g?([0-9a-f]{7,40}))?(\.dirty)?$/;
const parseVersion = (v) => {
  const m = VERSION.exec(v.trim());
  return m ? { number: m[1], commit: m[2] ?? null, dirty: Boolean(m[3]) } : null;
};

export function versionsMatch(expected, reported) {
  if (!expected || !reported) return false;
  if (expected.trim() === reported.trim()) return true;
  const a = parseVersion(expected);
  const b = parseVersion(reported);
  if (!a || !b || a.number !== b.number || a.dirty !== b.dirty) return false;
  if (!a.commit || !b.commit) return a.commit === b.commit;
  return a.commit.startsWith(b.commit) || b.commit.startsWith(a.commit);
}

// ---- 烧录中止差异化提示 ----

export function stopMessage({ erased = false, writeStarted = false, cancelled = false, oldVersion = null }) {
  if (writeStarted) return message("stop.partial");
  if (erased) return message("stop.erased");
  if (cancelled) return oldVersion ? message("stop.cancelled", { version: oldVersion }) : message("stop.cancelledUnknown");
  return oldVersion ? message("stop.failed", { version: oldVersion }) : message("stop.failedUnknown");
}

export const NO_TOUCH_LINE = message("transfer.noTouch");
export const WRIST_LINE = message("transfer.wrist");

export function transferLines(board) {
  return board?.worn ? [WRIST_LINE, NO_TOUCH_LINE] : [NO_TOUCH_LINE];
}

// ---- 脱敏会话日志与文件命名 ----

const formatArg = (arg) => {
  if (typeof arg === "string") return arg;
  if (arg instanceof Error) return `${arg.name}: ${arg.message}`;
  if (arg === undefined) return "undefined";
  try {
    return JSON.stringify(arg) ?? String(arg);
  } catch {
    return String(arg);
  }
};

export function createSessionLog({ now = () => new Date(), maxLines = 50000 } = {}) {
  const lines = [];
  const pendingBySource = new Map();
  let dropped = 0;
  const log = {
    add(source, ...args) {
      const raw = args.map(formatArg).join(" ");
      const pending = pendingBySource.get(source) ?? null;
      const { text, openState } = redactWithState(raw, pending);
      if (openState) pendingBySource.set(source, openState);
      else pendingBySource.delete(source);

      const stamp = now().toISOString();
      for (const part of text.split(/\r?\n/)) {
        if (lines.length >= maxLines) {
          lines.splice(maxLines / 2, 1);
          dropped++;
        }
        lines.push(`${stamp} [${source}] ${part}`);
      }
    },
    text() {
      const note = dropped ? [`(${dropped} lines from the middle of the session dropped)`] : [];
      return [...lines.slice(0, maxLines / 2), ...note, ...lines.slice(maxLines / 2)].join("\n") + "\n";
    },
    get length() {
      return lines.length;
    },
    teeConsole(target = console) {
      for (const level of ["log", "info", "warn", "error", "debug"]) {
        const original = target[level];
        target[level] = (...args) => {
          log.add(level, ...args);
          original.apply(target, args);
        };
      }
    },
  };
  return log;
}

// 生成自主规范日志文件名称：botbod-web-flasher-<board>-<YYYYMMDD-HHMMSS>.txt
export function logFileName(board, date) {
  const p = (n) => String(n).padStart(2, "0");
  const stamp = `${date.getFullYear()}${p(date.getMonth() + 1)}${p(date.getDate())}-${p(date.getHours())}${p(date.getMinutes())}${p(date.getSeconds())}`;
  return `botbod-web-flasher-${(board || "session").replace(/[^A-Za-z0-9_-]/g, "_")}-${stamp}.txt`;
}
