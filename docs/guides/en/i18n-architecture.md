# Multilingual Architecture & 5-Minute New-Language Contribution Guide

> Language: **English** | [简体中文](../i18n-architecture.md)

BotBod is built for a global open-source community from the ground up. Internationalization spans all four surfaces—**Web UI, Self-Hosted Hub, Native ESP32 Firmware, and Documentation**—and is continuously guarded locally and in CI by the pure-stdlib checker [scripts/check_i18n.py](../../../scripts/check_i18n.py) to prevent missing keys, mismatched placeholders, untranslated leaks, and broken documentation links.

---

## 1. Full-Stack i18n Architecture Overview

| Layer | Source Files | Locales & Baseline | Placeholder Format |
|---|---|---|---|
| **Web Console, Flasher, Avatar Gallery & React Console** | `web/i18n-core.js`, `web/i18n.js`, `web/console-i18n.js`, `web/avatars-i18n.js`, `console-ui/src/` (built into `console-dist/`) | `en` (international default), `zh-CN`, `ja` | Named `{placeholder}` tokens |
| **Self-Hosted Hub Backend** | `hub/src/botbod_hub/locales/*.json` (auto-discovered by `i18n.py`, supports `BOTBOD_DEFAULT_LANG`) | Anchored to `en.json`; unknown locales fall back to `en` | Named `{placeholder}` & format specs |
| **Native ESP32 Firmware** | `firmware/botbod-esp32/main/botbod_i18n.h` & `botbod_i18n.c` | `BB_STR_*` enum keys & dynamic `k_lang_meta` lookup | Ordered C `printf` specifiers (`%s`, `%d`, `%02u`, etc.) |
| **Open-Source Documentation** | `README.md`, `README.zh-CN.md`, `docs/guides/`, `docs/guides/en/` | English homepage + Simplified Chinese cross-links | Relative Markdown links |

---

## 2. Add a 3rd or 4th Language in 5 Minutes (Example: French `fr`)

### Step 1: Extend Web & React Console Dictionaries (~2 minutes)

1. Update the shared normalization core `web/i18n-core.js`:
   - Append `"fr"` to `SUPPORTED_LANGS`;
   - Add its primary-subtag mapping inside `tryNormalizeLang()` (for example `if (prefix === "fr") return "fr";`);
   - `detectInitialLang()`, `persistLang()`, and `syncLangToUrl()` automatically apply across all static pages and the React Console (keeping URL `?lang=` synchronized on switch so reloads never snap back);
2. Open `web/i18n.js`, `web/console-i18n.js`, and `web/avatars-i18n.js`:
   - Duplicate the frozen `en` locale block inside `STRINGS`, add `"fr": Object.freeze({ ... })`, and translate every entry;
3. Add `"fr"` to the language selectors (`web/index.html`, `web/avatars.html`, `web/console.html`, and `console-ui/src/components/AppShell.tsx` / `AuthView.tsx`), then run `cd console-ui && npm run typecheck && npm run build` to refresh `console-dist/`;
4. **Safety & Parity Rules**:
   - Keep **100% key parity** with `en`—no missing or extra keys;
   - Preserve every `{version}`, `{count}`, `{error}` placeholder identifier and format specifier verbatim;
   - Never embed raw HTML tags—all Web strings are injected strictly as plain text, and `console-ui/src/` must stay free of user-facing hardcoded Chinese strings.

### Step 2: Add a Hub Locale Bundle (~1 minute)

`hub/src/botbod_hub/i18n.py` **automatically discovers** all `hub/src/botbod_hub/locales/*.json` bundles at load time (no hardcoded locale allowlist):

1. Copy `hub/src/botbod_hub/locales/en.json` to `hub/src/botbod_hub/locales/fr.json`;
2. Translate all values while keeping every JSON key, list length, per-item `{placeholder}`, and format specifier identical to `en.json`, with no empty strings;
3. No code changes in `i18n.py` are required—`Accept-Language`, `X-BotBod-Lang`, `?lang=fr`, and `BOTBOD_DEFAULT_LANG=fr` work automatically.

### Step 3: Extend ESP32 Native Firmware Tables (~1 minute)

When `firmware/botbod-esp32/main/botbod_i18n.h` and `botbod_i18n.c` are present:

1. Append a new locale enum value to `botbod_lang_t` in `botbod_i18n.h` (for example `BOTBOD_LANG_FR`) and verify all `BB_STR_*` enum keys;
2. Update `k_lang_meta` and the new locale column in `k_i18n_table` inside `botbod_i18n.c` (`botbod_i18n_parse_code()` and `botbod_i18n_match_accept_language()` traverse `k_lang_meta` dynamically), and allow the new short code in `botbod_prov_core.c`'s serial `>lang=` normalizer, ensuring:
   - Every `BB_STR_*` enum key maps to a non-empty string;
   - Every C `printf` format specifier (`%s`, `%d`, `%u`, `%02u`, etc.) matches the English baseline in **exact count, flags, width, precision, type, and order** (critical for memory-safe `snprintf` calls on microcontrollers);
   - If your language introduces non-ASCII glyphs (accented Latin, Kana, Hangul, etc.), re-run `firmware/botbod-esp32/scripts/gen_ui_fonts.py` (which scans `botbod_i18n.c` automatically) to verify the embedded LVGL font covers those Unicode code points.

### Step 4: Optional Translated Docs & Cross-Links (~1 minute)

1. Follow the `README.zh-CN.md` and `docs/guides/en/` conventions with a clear top-of-page language switcher bar;
2. Ensure all relative internal Markdown links resolve to real files with zero broken targets.

---

## 3. Running the Full-Stack i18n CI Gate

Before committing or opening a pull request, run the i18n gate from the repository root:

```bash
# Human-readable detailed audit report (strict full-stack mode, used in CI)
.venv/bin/python scripts/check_i18n.py --root . --strict-full --verbose

# Machine-readable JSON output for CI pipelines
.venv/bin/python scripts/check_i18n.py --root . --strict-full --format json

# Run the checker unit tests and linter
.venv/bin/pytest -q scripts/tests/test_check_i18n.py
.venv/bin/ruff check scripts/check_i18n.py scripts/tests/test_check_i18n.py
```

### Rule Reference & Remediation

| Rule ID | Cause | How to Fix |
|---|---|---|
| `AUDIT-EMPTY` / `AUDIT-MISSING` | Empty scan directory or missing required i18n directory/bundle (fail-closed) | Restore the missing locale directory, dictionary, or guide |
| `WEB-KEYS` | Missing or extra translation keys in `web/*i18n.js` | Align the locale's key set 100% with the baseline locale |
| `WEB-EMPTY` | Empty string value (outside controlled intentional exceptions) | Provide a non-empty translation |
| `WEB-PLACEHOLDER` | `{placeholder}` or format specifier mismatch across languages | Keep exact placeholder variable names and format specifiers across all locales |
| `WEB-EN-CJK` | Chinese characters detected in an `en` entry | Replace with clean English wording |
| `HUB-KEYS` / `HUB-EMPTY` / `HUB-LIST-LEN` / `HUB-PLACEHOLDER` / `HUB-EN-CJK` | Missing/extra keys, empty values, list length mismatch, per-item placeholder/spec mismatch, or CJK leak in `hub/src/botbod_hub/locales/*.json` | Sync the reported locale JSON and list items against `en.json` |
| `FW-KEYS` / `FW-EMPTY` / `FW-PLACEHOLDER` / `FW-EN-CJK` | Missing `BB_STR_*` entries, empty strings, `printf` specifier flags/width/precision/order mismatch, or CJK characters in English table | Align `botbod_i18n.c` tables with `botbod_i18n.h` and match `%s`/`%d`/`%02u` specifiers exactly |
| `DOCS-LINK` / `DOCS-CROSSLINK` / `DOCS-EN-CJK` | Missing `README.md` ↔ `README.zh-CN.md` cross-link, broken relative link, or CJK leak in English docs | Fix the relative Markdown path or translate the remaining text to clean English |
| `CONSOLE-UI-CJK` / `CONSOLE-DIST-SYNC` | User-facing hardcoded Chinese in `console-ui/src/`, or missing/stale `console-dist/` bundle | Move text to `web/console-i18n.js` and rebuild with `cd console-ui && npm run build` |

Exit codes: `0` = all checks passed, `1` = one or more i18n violations detected, `2` = CLI argument or runtime error (fail-closed).
