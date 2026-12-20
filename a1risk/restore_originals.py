"""Offline recovery only. Never execute or extract untrusted models or PR code."""
import argparse
import getpass
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import originals as o


def receiver_key(backup=None):
    if backup:
        private = serialization.load_pem_private_key(
            backup.read_bytes(), getpass.getpass("备份口令：").encode())
    else:
        import win32crypt
        path = Path(os.environ["LOCALAPPDATA"]) / "A1原件接收" / "接收密钥_v1.dpapi"
        data = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)[1]
        private = serialization.load_der_private_key(data, None)
    if private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ) != o.PUBLIC_DER:
        raise ValueError("私钥与接收公钥不匹配")
    return private


def _decrypt(folder, output, private, *, kind=o.FORMAT):
    with (folder / "manifest.json").open("rb") as handle:
        manifest = o.verify_manifest(handle.read(128 * 1024 + 1), kind=kind)
    if kind == o.TRAINING and sum(p["size"] for p in manifest["parts"]) > 17 * 1024**2:
        raise ValueError("训练包超限")
    secret = private.decrypt(bytes.fromhex(manifest["wrapped"]), o.OAEP)
    cipher = AESGCM(secret)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        validated = Path(tmp) / "records.zip"
        with validated.open("xb") as stream:
            for n, part in enumerate(manifest["parts"], 1):
                with (folder / part["name"]).open("rb") as f:
                    raw = f.read(part["size"] + 1)
                if len(raw) != part["size"] or hashlib.sha256(raw).hexdigest() != part["sha256"]:
                    raise ValueError("密文分块缺失或已损坏")
                stream.write(cipher.decrypt(n.to_bytes(12, "big"), raw, o.aad(manifest["batch"], n, kind)))
        os.link(validated, output)
    return manifest


def restore(folder, output, private):
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        validated = Path(tmp) / "checked.zip"
        manifest = _decrypt(folder, validated, private)
        with zipfile.ZipFile(validated) as z:
            if any(p.compress_type != zipfile.ZIP_STORED or p.file_size != p.compress_size
                   for p in z.infolist()) or z.getinfo("打印记录.json").file_size > 256 * 1024**2:
                raise ValueError("不支持的原件结构")
            index = json.loads(z.read("打印记录.json"))
            if index["author"] != manifest["author"] or index["format"] != o.FORMAT:
                raise ValueError("记录和签名清单不匹配")
            names = {"打印记录.json"}
            for digest, kind, size in index["files"]:
                name = f"{digest}.{kind}"
                if (not o.c.HEX.fullmatch(digest) or kind not in ("3mf", "stl", "gcode") or
                        name in names or z.getinfo(name).file_size != size):
                    raise ValueError("原件索引错误")
                names.add(name)
                with z.open(name) as src:
                    if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                        raise ValueError("原件摘要不一致")
            if len(names) != len(z.infolist()) or names != set(z.namelist()):
                raise ValueError("发现未登记的附件")
        os.link(validated, output)  # same volume, never replace an existing file
    return len(index["records"])


def main():
    parser = argparse.ArgumentParser(description="离线恢复 A1 加密原件，不自动解压或运行文件")
    commands = parser.add_subparsers(dest="cmd", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("output", type=Path)
    recover = commands.add_parser("restore")
    recover.add_argument("folder", type=Path)
    recover.add_argument("output", type=Path)
    recover.add_argument("--key", type=Path)
    args = parser.parse_args()
    if args.cmd == "backup":
        private = receiver_key()
        password = getpass.getpass("新备份口令（至少 16 字符）：")
        if len(password) < 16 or password != getpass.getpass("确认口令："):
            raise ValueError("口令太短或两次不一致")
        data = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.BestAvailableEncryption(password.encode()))
        with args.output.open("xb") as file:
            file.write(data)
        print("已导出加密私钥，请异地保管，切勿提交到仓库")
    else:
        count = restore(args.folder, args.output, receiver_key(args.key))
        print(f"已校验并恢复 {count} 盘。请在隔离环境审查，切勿直接运行刀路。")


if __name__ == "__main__":
    main()
