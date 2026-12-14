#!/usr/bin/env python3
"""用内存扫出的 SQLCipher 密钥解密微信 4.x 本地库，导出精确公众号清单。

用法: python3 wx_decrypt_export.py keys.txt
keys.txt 每行: KEY <96hex>（前 64 为 enc_key，后 32 为 salt）

流程（实现指南 §3.4/§6/§7）：
  1. 遍历 xwechat_files/*/db_storage 下 >=4096 字节的 .db，读前 16 字节 salt
  2. 候选按 salt 匹配 -> 第一页 HMAC-SHA512 校验（唯一判据）
  3. 校验通过的 contact 库逐页 AES-256-CBC 解密到 /private/tmp 工作副本
  4. 从解密库提取 username LIKE 'gh_%' 的昵称，输出临时清单
     /private/tmp/wx_decrypt/mp_exact_full.tsv（gh_id<TAB>名称<TAB>alias）
"""
import hashlib
import hmac
import re
import sqlite3
import struct
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE = 4096
DB_ROOT = Path.home() / (
    "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files")
OUT_DIR = Path("/private/tmp/wx_decrypt")


def load_candidates(path):
    """返回 (by_salt, loose, passes)
    keys.txt 行格式: KEY <96hex> 或 PASS <hex passphrase>（分支 B）"""
    by_salt = {}
    loose = set()
    passes = set()
    for line in Path(path).read_text().splitlines():
        s = line.strip()
        if s.startswith("PASS "):
            h = s[5:].lower()
            if re.fullmatch(r"[0-9a-f]+", h) and len(h) >= 8:
                passes.add(h)
            continue
        h = s.removeprefix("KEY ").lower()
        if re.fullmatch(r"[0-9a-f]{96}", h):
            by_salt.setdefault(h[64:], set()).add(h[:64])
        elif re.fullmatch(r"[0-9a-f]{64}", h):
            loose.add(h)
    return by_salt, loose, passes


def mac_key_of(enc_key, salt):
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)


def page1_ok(raw, enc_key):
    if len(raw) < PAGE:
        return False
    salt = raw[:16]
    mk = mac_key_of(enc_key, salt)
    msg = raw[16:4032] + struct.pack("<I", 1)
    return hmac.new(mk, msg, hashlib.sha512).digest() == raw[4032:4096]


def decrypt_db(src, dst, enc_key):
    raw = src.read_bytes()
    if len(raw) % PAGE:
        raise RuntimeError(f"{src.name} 长度非整页: {len(raw)}")
    salt = raw[:16]
    mk = mac_key_of(enc_key, salt)
    out = bytearray()
    for p in range(len(raw) // PAGE):
        page = raw[p * PAGE:(p + 1) * PAGE]
        start = 16 if p == 0 else 0
        msg = page[start:4032] + struct.pack("<I", p + 1)
        if hmac.new(mk, msg, hashlib.sha512).digest() != page[4032:4096]:
            raise RuntimeError(f"{src.name} 第{p + 1}页 HMAC 失败")
        iv = bytes(page[4016:4032])
        ct = bytes(page[16:4016]) if p == 0 else bytes(page[0:4016])
        d = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
        pt = d.update(ct) + d.finalize()
        if p == 0:
            out += b"SQLite format 3\x00" + pt + b"\x00" * 80
        else:
            out += pt + b"\x00" * 80
    dst.write_bytes(bytes(out))


def collect_dbs():
    dbs = []
    for d in DB_ROOT.glob("*/db_storage/**/*.db"):
        try:
            if d.stat().st_size >= PAGE and not d.name.endswith(("-wal", "-shm", "-journal")):
                dbs.append(d)
        except OSError:
            pass
    return dbs


def extract_mps(db_path):
    """提取公众号记录：username 以 gh_ 开头，昵称列兼容 nickname/nick_name。
    同时返回 alias 用于去重。"""
    out = {}
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    tables = [r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    for t in tables:
        try:
            cols = [r[1].lower() for r in c.execute(f'PRAGMA table_info("{t}")')]
        except sqlite3.DatabaseError:
            continue
        ucol = next((k for k in ("username", "strusername") if k in cols), None)
        ncol = next((k for k in ("nick_name", "nickname", "strnickname",
                                 "displayname") if k in cols), None)
        if not (ucol and ncol):
            continue
        acol = "alias" if "alias" in cols else "''"
        # local_type=1 才是关注中；0 是取关缓存，其余为服务号/特殊类型
        cond = " AND local_type=1" if "local_type" in cols else ""
        q = (f'SELECT "{ucol}", "{ncol}", "{acol}" FROM "{t}" '
             f'WHERE "{ucol}" LIKE \'gh\\_%\' ESCAPE \'\\\'' + cond)
        if "delete_flag" in cols:
            q += " AND delete_flag=0"
        try:
            rows = list(c.execute(q))
        except sqlite3.DatabaseError:
            continue
        for u, n, a in rows:
            if u:
                out[str(u)] = (str(n or u), str(a or ""))
    return out


def main():
    keys_file = sys.argv[1] if len(sys.argv) > 1 else "keys.txt"
    by_salt, loose, passes = load_candidates(keys_file)
    print(f"候选密钥 {sum(len(v) for v in by_salt.values())} 条"
          f"（salt 索引 {len(by_salt)} 组，无 salt 变体 {len(loose)} 条，"
          f"passphrase {len(passes)} 条）")
    OUT_DIR.mkdir(exist_ok=True)

    def key_cands_for(salt_hex):
        ks = [(k, "raw") for k in list(by_salt.get(salt_hex, ())) + sorted(loose)]
        for ph in passes:
            variants = {bytes.fromhex(ph), ph.encode()}
            for pwb in variants:
                enc = hashlib.pbkdf2_hmac(
                    "sha512", pwb, bytes.fromhex(salt_hex), 256000, 32)
                ks.append((enc.hex(), "pbkdf2"))
        return ks

    matched, unresolved = {}, []
    for db in collect_dbs():
        salt = db.read_bytes()[:16].hex()
        hit = None
        for kh, _kind in key_cands_for(salt):
            if page1_ok(db.read_bytes()[:PAGE], bytes.fromhex(kh)):
                hit = kh
                break
        if hit:
            matched[str(db)] = hit
        else:
            unresolved.append(str(db))
    print(f"密钥匹配 {len(matched)} 库，未匹配 {len(unresolved)} 库")
    for u in unresolved:
        print("  未匹配:", Path(u).relative_to(DB_ROOT))

    # 解密 contact 相关库并导出
    all_mps = {}
    for path, kh in matched.items():
        p = Path(path)
        if "contact" not in p.name.lower() and "contact" not in str(p).lower():
            continue
        dst = OUT_DIR / (p.parent.name + "_" + p.name)
        try:
            decrypt_db(p, dst, bytes.fromhex(kh))
        except Exception as exc:
            print(f"解密失败 {p.name}: {exc}")
            continue
        try:
            mps = extract_mps(dst)
        except Exception as exc:
            print(f"读取失败 {dst.name}: {exc}")
            continue
        if mps:
            print(f"{p.name}: 提取到 {len(mps)} 个公众号")
            all_mps.update(mps)
    if not all_mps:
        sys.exit("没有提取到公众号记录——请把上面对全部匹配库都跑一遍 extract 再排查表名")
    # 中间清单只落临时目录（随 /private/tmp/wx_decrypt 一起清理），
    # 持久产物只有 需要确认的公众号列表.txt（由 mp_blacklist_sync 生成）
    tsv3 = OUT_DIR / "mp_exact_full.tsv"
    lines3 = [f"{w}\t{v[0]}\t{v[1]}" for w, v in sorted(all_mps.items())]
    tsv3.write_text("\n".join(lines3) + "\n", encoding="utf-8")
    print(f"\n共 {len(all_mps)} 个公众号 -> {tsv3}")


if __name__ == "__main__":
    main()
