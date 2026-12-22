#!/usr/bin/env python3
"""Static unpacker for obfuscated EdLink JS chunks (obfuscator.io string-array style).

Extracts decoder + string-array + rotation IIFE from a JS file, runs ONLY those pure
definitions in a locked-down Node vm context (no require/process/network/timers),
resolves decoder aliases and writes `<name>.unpacked.js` with every decoder call
replaced by its JSON literal string.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

TMP = Path("/data/data/com.termux/files/usr/tmp/opencode")
TMP.mkdir(parents=True, exist_ok=True)


def brace_match(text: str, start_brace: int) -> int:
    depth = 0
    i = start_brace
    n = len(text)
    in_str = None
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
        else:
            if ch in "\"'`":
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    raise ValueError("unbalanced braces")


def extract_snippets(text: str):
    arrs = []
    for m in re.finditer(r"function\s+([A-Za-z0-9_$]+)\s*\(\)\s*\{\s*var\s+[A-Za-z0-9_$]+\s*=\s*\[", text):
        name = m.group(1)
        try:
            end = brace_match(text, text.index("{", m.start()))
        except ValueError:
            continue
        arrs.append((name, m.start(), text[m.start():end]))

    results = []
    for arr_name, arr_start, arr_src in arrs:
        dec_name = None
        dec_src = None
        for m in re.finditer(r"function\s+([A-Za-z0-9_$]+)\s*\(([^)]*)\)\s*\{", text):
            try:
                end = brace_match(text, m.end() - 1)
            except ValueError:
                continue
            body = text[m.end() - 1:end]
            if arr_name + "()" in body and "return" in body and len(body) < 4000 and m.group(1) != arr_name:
                dec_name = m.group(1)
                dec_src = text[m.start():end]
                break
        rot_src = None
        for m in re.finditer(r"\}\s*\(\s*" + re.escape(arr_name) + r"\s*,\s*0x[0-9a-fA-F]+\s*\)", text):
            close = m.end()
            k = text.rfind("(function(", 0, m.start())
            if k != -1:
                rot_src = text[k:close] + ")"
                break
        results.append({"arr_name": arr_name, "arr": arr_src, "dec_name": dec_name, "dec": dec_src, "rot": rot_src})
    return results


def collect_aliases(text: str, dec_name: str):
    aliases = {dec_name}
    changed = True
    it = 0
    while changed and it < 10:
        changed = False
        it += 1
        alt = "|".join(re.escape(a) for a in aliases)
        for m in re.finditer(r"([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(" + alt + r")\b", text):
            ident = m.group(1)
            if ident not in aliases and ident != dec_name:
                aliases.add(ident)
                changed = True
    return sorted(aliases)


NODE_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const ctx = vm.createContext(Object.create(null));
const out = [];
for (const s of payload.snippets) {
  try {
    if (!s.dec || !s.arr) { out.push({dec_name: s.dec_name, err: 'missing decoder/array'}); continue; }
    vm.runInContext(s.dec, ctx, {timeout: 1000});
    vm.runInContext(s.arr, ctx, {timeout: 1000});
    if (s.rot) vm.runInContext(s.rot, ctx, {timeout: 5000});
    ctx.__dec = ctx[s.dec_name];
    const text = payload.text;
    const aliasAlt = s.aliases.map(a => a.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|');
    const re = new RegExp('(?:' + aliasAlt + ')\\(\\s*(0x[0-9a-fA-F]+)\\s*\\)', 'g');
    let count = 0; let ok = 0; let failed = 0;
    let replaced = text.replace(re, function(_full, hex) {
      count++;
      let v;
      try { v = ctx.__dec(parseInt(hex, 16)); } catch (e) { v = null; }
      if (typeof v !== 'string') { failed++; return _full; }
      ok++;
      return JSON.stringify(v);
    });
    out.push({dec_name: s.dec_name, arr_name: s.arr_name, aliases: s.aliases.length, count: count, ok: ok, failed: failed, replaced_len: replaced.length});
    if (payload.outfile && replaced.length > 0) {
      fs.writeFileSync(payload.outfile, replaced);
    }
  } catch (e) { out.push({dec_name: s.dec_name, err: String(e)}); }
}
console.log(JSON.stringify(out));
"""


def unpack_file(path: Path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    snippets = extract_snippets(text)
    print(f"[{path.name}] snippets: {len(snippets)}")
    dec_name = None
    for s in snippets:
        print("  dec:", s["dec_name"], "arr:", s["arr_name"], "rot:", bool(s["rot"]), "dec_len:", len(s["dec"] or ""))
        if s["dec_name"]:
            dec_name = s["dec_name"]
            s["aliases"] = collect_aliases(text, dec_name)
            print("  aliases:", len(s["aliases"]))
    if not snippets or not dec_name:
        print("  no decoder found, skip")
        return None
    harness = TMP / "edlink_unpack_harness.js"
    harness.write_text(NODE_HARNESS)
    payload = TMP / "edlink_unpack_payload.json"
    dest = path.parent / (path.stem + ".unpacked.js")
    payload.write_text(json.dumps({"text": text, "snippets": snippets, "outfile": str(dest)}))
    r = subprocess.run(["node", str(harness), str(payload)], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        print("  node rc", r.returncode, r.stderr[:500])
        return None
    infos = json.loads(r.stdout)
    print("  result:", json.dumps(infos)[:800])
    if dest.exists():
        print("  wrote", dest.name, dest.stat().st_size, "bytes")
    return dest


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        try:
            unpack_file(Path(arg))
        except Exception as e:
            print("ERR", arg, repr(e))
