"""Minimal, mechanical fixes for pass-through DBCs that have BLOCKING issues (canedge-dbc dbc_lint errors).

Policy (agreed): a source DBC that lints without errors is copied unchanged. Only when the linter reports errors
do we apply the smallest text edit that removes each one, and every edit is logged for the build report.
Cosmetic findings (line endings, value-table style, long comments, ...) are never a reason to edit.

All edits work on the raw text, so everything else in the file stays byte-identical. One exception: a file that Vector
CANdb++ cannot open because its sections are in the wrong order gets its statements moved (`fix_structure`).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from .common import ROOT

AI_SKILLS = ROOT.parent.parent / "canedge" / "canedge-ai-skills"
LINT = AI_SKILLS / ".claude" / "skills" / "canedge-dbc" / "scripts" / "dbc_lint.py"
LINT_PY = AI_SKILLS / ".venv" / "Scripts" / "python.exe"
sys.path.insert(0, str(LINT.parent))
from dbc_syntax import fix_spacing_line, fix_structure  # noqa: E402

FILLER = re.compile(r"(?i)^(zeros?|zero_?\d*|new_signal|unknown|unk|set_me|padding|pad|reserved|res|xxx|"
                    r"checksum_?\w*|counter_?\w*)[_\d]*$")
MAX_DROP_SHARE = 0.25  # exclude a file if more than this share of its signals would have to go


def lint(path: Path) -> dict:
    r = subprocess.run([str(LINT_PY), str(LINT), str(path), "--json"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return json.loads(r.stdout)


def errors(rep: dict) -> list[dict]:
    return [i for i in rep["issues"] if i["severity"] == "error"]


# ------------------------------------------------------------------ text helpers
def _ids_in_bo_lines(text: str) -> list[int]:
    return [int(m[1]) for m in re.finditer(r"^BO_ (\d+) ", text, re.M)]


def replace_msg_id(text: str, old: int, new: int) -> str:
    o, n = str(old), str(new)
    pats = [
        (rf"^(BO_ ){o}(\s)", rf"\g<1>{n}\g<2>"),
        (rf"^(CM_ (?:BO_|SG_) ){o}(\s)", rf"\g<1>{n}\g<2>"),
        (rf'^(BA_ "[^"]*" (?:BO_|SG_) ){o}(\s)', rf"\g<1>{n}\g<2>"),
        (rf"^(VAL_ ){o}(\s)", rf"\g<1>{n}\g<2>"),
        (rf"^(SG_MUL_VAL_ ){o}(\s)", rf"\g<1>{n}\g<2>"),
        (rf"^(BO_TX_BU_ ){o}(\s)", rf"\g<1>{n}\g<2>"),
        (rf"^(SIG_VALTYPE_ ){o}(\s)", rf"\g<1>{n}\g<2>"),
    ]
    for p, r in pats:
        text = re.sub(p, r, text, flags=re.M)
    return text


def _msg_block_span(text: str, msg_id: int) -> tuple[int, int] | None:
    m = re.search(rf"^BO_ {msg_id} .*$", text, re.M)
    if not m:
        return None
    end = m.end()
    for line in re.finditer(r"^.*$", text[m.end() + 1:], re.M):
        if not line[0].strip().startswith("SG_"):
            break
        end = m.end() + 1 + line.end()
    return m.start(), end


def rename_signal(text: str, msg_id: int, old: str, new: str) -> str:
    span = _msg_block_span(text, msg_id)
    if span:
        a, b = span
        block = re.sub(rf"^(\s*SG_ ){re.escape(old)}(\s)", rf"\g<1>{new}\g<2>", text[a:b], flags=re.M)
        text = text[:a] + block + text[b:]
    i = str(msg_id)
    o = re.escape(old)
    for p, r in [
        (rf"^(CM_ SG_ {i} ){o}(\s)", rf"\g<1>{new}\g<2>"),
        (rf'^(BA_ "[^"]*" SG_ {i} ){o}(\s)', rf"\g<1>{new}\g<2>"),
        (rf"^(VAL_ {i} ){o}(\s)", rf"\g<1>{new}\g<2>"),
        (rf"^(SG_MUL_VAL_ {i} ){o}(\s)", rf"\g<1>{new}\g<2>"),
        (rf"^(SG_MUL_VAL_ {i} \S+ ){o}(\s)", rf"\g<1>{new}\g<2>"),
        (rf"^(SIG_VALTYPE_ {i} ){o}(\s)", rf"\g<1>{new}\g<2>"),
    ]:
        text = re.sub(p, r, text, flags=re.M)
    return text


def drop_signal(text: str, msg_id: int, name: str) -> str:
    span = _msg_block_span(text, msg_id)
    if span:
        a, b = span
        block = re.sub(rf"^\s*SG_ {re.escape(name)}\s.*(\r?\n)?", "", text[a:b], flags=re.M)
        text = text[:a] + block.rstrip("\r\n") + text[b:]
    i, n = str(msg_id), re.escape(name)
    for p in [rf"^CM_ SG_ {i} {n}\s[\s\S]*?\";\s*$", rf'^BA_ "[^"]*" SG_ {i} {n}\s.*$', rf"^VAL_ {i} {n}\s.*$",
              rf"^SG_MUL_VAL_ {i} {n}\s.*$", rf"^SIG_VALTYPE_ {i} {n}\s.*$"]:
        text = re.sub(p + r"(\r?\n)?", "", text, flags=re.M)
    return text


def drop_message(text: str, msg_id: int) -> str:
    span = _msg_block_span(text, msg_id)
    if span:
        a, b = span
        text = text[:a] + text[b:].lstrip("\r\n")
    i = str(msg_id)
    for p in [rf"^CM_ (?:BO_|SG_) {i}\s[\s\S]*?\";\s*$", rf'^BA_ "[^"]*" (?:BO_|SG_) {i}\s.*$',
              rf"^VAL_ {i}\s.*$", rf"^SG_MUL_VAL_ {i}\s.*$", rf"^SIG_VALTYPE_ {i}\s.*$",
              rf"^BO_TX_BU_ {i}\s.*$"]:
        text = re.sub(p + r"(\r?\n)?", "", text, flags=re.M)
    return text


def add_long_name_attr(text: str, kind: str, items: list[tuple[str, str]]) -> str:
    """kind 'BO_' -> SystemMessageLongSymbol, 'SG_' -> SystemSignalLongSymbol. items = [(ref, full name)]"""
    attr = "SystemMessageLongSymbol" if kind == "BO_" else "SystemSignalLongSymbol"
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    if not any(f'"{attr}"' in ln and ln.startswith("BA_DEF_ ") for ln in lines):
        idx = max((k for k, ln in enumerate(lines) if ln.startswith("BA_DEF_ ")), default=None)
        if idx is None:
            idx = next((k - 1 for k, ln in enumerate(lines) if ln.startswith(("BA_DEF_DEF_", "BA_ ", "VAL_ ",
                                                                             "SG_MUL_VAL_"))), len(lines) - 1)
        lines.insert(idx + 1, f'BA_DEF_ {kind}  "{attr}" STRING ;')
        idx_dd = max((k for k, ln in enumerate(lines) if ln.startswith(("BA_DEF_DEF_", "BA_DEF_ "))))
        lines.insert(idx_dd + 1, f'BA_DEF_DEF_  "{attr}" "";')
    idx_ba = max((k for k, ln in enumerate(lines) if ln.startswith(("BA_ ", "BA_DEF_DEF_", "BA_DEF_ "))))
    for ref, full in items:
        idx_ba += 1
        lines.insert(idx_ba, f'BA_ "{attr}" {kind} {ref} "{full}";')
    return nl.join(lines)


# ------------------------------------------------------------------ fixes
def _msg_id_by_name(text: str) -> dict[str, int]:
    return {m[2]: int(m[1]) for m in re.finditer(r"^BO_ (\d+) (\w+)\s*:", text, re.M)}


def _signal_counts(text: str) -> int:
    return len(re.findall(r"^\s*SG_ ", text, re.M))


def fix(text: str, path_for_lint: Path, name: str, log: list[dict], max_rounds: int = 4) -> tuple[str | None, dict]:
    """Returns (fixed text or None if excluded, final lint report). Writes intermediate text to path_for_lint."""
    n_signals = max(1, _signal_counts(text))
    dropped = 0

    def note(kind, msg):
        log.append({"dbc": name, "level": "fix", "kind": kind, "msg": msg})

    # Pre-lint mechanical fixes for issues that stop the raw parser / cantools from loading at all
    new = re.sub(r'^CM_ SG_ (\d+) (".*";)\s*$', r"CM_ BO_ \1 \2", text, flags=re.M)
    if new != text:
        note("cm-sg-without-signal", "CM_ SG_ <id> \"...\" without signal name -> CM_ BO_ (message comment)")
        text = new
    new = re.sub(r'^CM_ (\d+) (")', r"CM_ BO_ \1 \2", text, flags=re.M)
    if new != text:
        note("cm-bare-id", "CM_ <id> \"...\" without object type -> CM_ BO_ <id>")
        text = new
    new = re.sub(r'^(CM_ "[^"]*")\s*$', r"\1;", text, flags=re.M)
    if new != text:
        note("cm-semicolon", "comment without closing ';' completed")
        text = new
    new = re.sub(r'^(VAL_ \d+ \w+ .*")[ \t]+-?\d+[ \t]*$', r"\1 ;", text, flags=re.M)
    if new != text:
        note("val-truncated", "truncated VAL_ line (last key without label) cut after the last complete entry")
        text = new
    new = re.sub(r'^(VAL_ \d+ \w+ .*")[ \t]*$', r"\1 ;", text, flags=re.M)
    if new != text:
        note("val-semicolon", "VAL_ line without closing ';' completed")
        text = new
    sg_num = re.compile(r"^(\s*SG_ .*?)(\([^)]*\)\s*\[[^\]]*\])", re.M)
    new = sg_num.sub(lambda m: m[1] + re.sub(r"(?<![\d.])\.(\d)", r"0.\1", m[2]), text)
    if new != text:
        note("float-leading-dot", "numbers written as '.25' -> '0.25' in SG_ factor/offset/range")
        text = new
    new = re.sub(r"^(BO_ \d+ \w+) +:", r"\1:", text, flags=re.M)
    if new != text:
        note("bo-colon-spacing", "'BO_ <id> <name> :' -> '<name>:' (webCAN's parser rejects the space)")
        text = new
    new = re.sub(r"^(BO_ \d+ )(\d\w*)(\s*:)", r"\1_\2\3", text, flags=re.M)
    if new != text:
        note("msg-name-digit", "message name starting with a digit -> '_' prefix")
        text = new
    new = re.sub(r"^(\s*SG_ \w+) m (?=:)", r"\1 M ", text, flags=re.M)
    if new != text:
        note("mux-marker", "'m' without value on a multiplexor signal -> 'M'")
        text = new
    new = re.sub(r"^(\s*SG_ \w+(?: M| m\d+M?| m\d+)?)\s*:\s*(?=\d)", r"\1 : ", text, flags=re.M)
    if new != text:
        note("sg-colon-spacing", "SG_ ' : ' separator spacing normalized (CSS decoders skip signals without it)")
        text = new

    lines = text.splitlines(keepends=True)
    fixed = [fix_spacing_line(ln) for ln in lines]
    n = sum(a != b for a, b in zip(lines, fixed))
    if n:
        note("decoder-spacing", f"Spaces corrected in {n} message / signal lines (the CSS MF4 decoders skip them otherwise)")
        text = "".join(fixed)

    rep = {}
    for _ in range(max_rounds):
        try:
            text, moved = fix_structure(text)
        except ValueError as e:  # a statement that cannot be read: the linter reports it, the file is excluded
            moved = []
            log.append({"dbc": name, "level": "warn", "msg": f"structure not checked: {e}"})
        for m in moved:
            note("structure", m)
        path_for_lint.write_text(text, encoding="utf-8", newline="")
        rep = lint(path_for_lint)
        errs = errors(rep)
        if not errs:
            break
        by_name = _msg_id_by_name(text)
        changed = False
        # extended IDs: one pass for all
        ext = [e for e in errs if e["check"] == "can-id" and "set bit 31" in e["text"]]
        if ext:
            for mid in _ids_in_bo_lines(text):
                if 0x7FF < mid < 0x80000000:
                    text = replace_msg_id(text, mid, mid | 0x80000000)
            note("can-id", f"{len(ext)} message(s) with a 29-bit ID: Extended flag (bit 31) set")
            changed = True
            continue
        long_msgs, renames, long_sigs, beyond = [], [], [], []
        overlaps: dict[tuple[str, str], str] = {}
        for e in errs:
            c, msg, sig = e["check"], e.get("message"), e.get("signal")
            if c == "msg-name" and msg and len(msg) > 32:
                long_msgs.append(msg)
            elif c == "sig-name" and sig and re.match(r"\d", sig) and msg in by_name:
                renames.append((msg, sig))
            elif c == "sig-name" and sig and len(sig) > 32 and msg in by_name:
                long_sigs.append((msg, sig))
            elif c == "sig-bit-fit" and msg in by_name and sig and msg != "VECTOR__INDEPENDENT_SIG_MSG":
                beyond.append((msg, sig))
            elif c == "sig-overlap" and msg in by_name:
                m = re.search(r'signals "(\w+)" \(line \d+\) and "(\w+)" overlap', e["text"])
                if m:
                    a, b = m[1], m[2]
                    victim = a if FILLER.match(a) and not FILLER.match(b) else b
                    overlaps[(msg, victim)] = a if victim == b else b
            elif c == "sig-min-max" and msg in by_name and sig:
                span = _msg_block_span(text, by_name[msg])
                pat = re.compile(rf"^(\s*SG_ {re.escape(sig)}\s.*\[)([^|\]]+)\|([^\]]+)(\].*)$", re.M)
                k = 0
                if span:
                    block, k = pat.subn(lambda m: f"{m[1]}{m[3]}|{m[2]}{m[4]}", text[span[0]:span[1]])
                    text = text[:span[0]] + block + text[span[1]:]
                if k:
                    note("sig-min-max", f"{msg}.{sig}: Min/max swapped")
                    changed = True
            elif c == "sig-bit-fit" and msg == "VECTOR__INDEPENDENT_SIG_MSG" and msg in by_name:
                text = drop_message(text, by_name[msg])
                note("vector-pseudo-message", "VECTOR__INDEPENDENT_SIG_MSG (no CAN frame) removed")
                by_name.pop(msg)
                changed = True
        if long_msgs:
            items = []
            used = {k.lower() for k in by_name}
            for msg in dict.fromkeys(long_msgs):
                short = msg[:32]
                k = 2
                while short.lower() in used:
                    short = msg[:30] + f"{k:02d}"
                    k += 1
                used.add(short.lower())
                text = re.sub(rf"^(BO_ {by_name[msg]} ){re.escape(msg)}(\s*:)", rf"\g<1>{short}\g<2>", text,
                              flags=re.M)
                items.append((str(by_name[msg]), msg))
            text = add_long_name_attr(text, "BO_", items)
            note("msg-name", f"{len(items)} message name(s) > 32 chars shortened; full name in "
                             "SystemMessageLongSymbol")
            changed = True
        for msg, sig in dict.fromkeys(renames):
            text = rename_signal(text, by_name[msg], sig, "_" + sig)
            note("sig-name", f"{msg}.{sig} -> _{sig} (names must not start with a digit)")
            changed = True
        if long_sigs:
            items = []
            per_msg: dict[str, set[str]] = {}
            for msg, sig in dict.fromkeys(long_sigs):
                span = _msg_block_span(text, by_name[msg])
                used = per_msg.setdefault(msg, {m[1].lower() for m in re.finditer(
                    r"^\s*SG_ (\w+)", text[span[0]:span[1]], re.M)} if span else set())
                short = sig[:32]
                k = 2
                while short.lower() in used:
                    short = sig[:30] + f"{k:02d}"
                    k += 1
                used.add(short.lower())
                text = rename_signal(text, by_name[msg], sig, short)
                items.append((f"{by_name[msg]} {short}", sig))
            text = add_long_name_attr(text, "SG_", items)
            note("sig-name-long", f"{len(items)} signal name(s) > 32 chars shortened; full name in "
                                  "SystemSignalLongSymbol")
            changed = True
        for msg, sig in dict.fromkeys(beyond):
            text = drop_signal(text, by_name[msg], sig)
            dropped += 1
            note("sig-bit-fit", f"{msg}.{sig} dropped: Lies beyond the message length (can never decode)")
            changed = True
        for (msg, victim), kept in overlaps.items():
            text = drop_signal(text, by_name[msg], victim)
            dropped += 1
            note("sig-overlap", f"{msg}.{victim} dropped: Overlaps {kept} (bits shared in the same frame)")
            changed = True
        if dropped / n_signals > MAX_DROP_SHARE:
            log.append({"dbc": name, "level": "exclude",
                        "msg": f"{dropped} of {n_signals} signals overlap - file excluded"})
            return None, rep
        if not changed:
            break
    if errors(rep):
        log.append({"dbc": name, "level": "exclude",
                    "msg": "blocking lint errors remain: " + "; ".join(e["text"][:120] for e in errors(rep)[:3])})
        return None, rep
    return text, rep
