"""受控原图仓。用显式计划入库，内容寻址，先校验后发布，不删除旧文件。"""
import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image


def sha(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def safe(root, relative):
    root = root.resolve()
    name = Path(relative)
    candidate = root / name
    if name.is_absolute() or ".." in name.parts or candidate.resolve() != candidate:
        raise ValueError(f"路径越界或软链接 {relative}")
    return candidate


def media(path):
    if path.suffix.lower() == ".svg":
        tree = ElementTree.parse(path)
        if tree.getroot().tag.split("}")[-1] != "svg":
            raise ValueError("not SVG")
        return {"mime": "image/svg+xml", "integrity": "parsed_svg"}
    with Image.open(path) as image:
        info = dict(width=image.width, height=image.height, mime=Image.MIME[image.format],
                    frames=getattr(image, "n_frames", 1), integrity="decoded")
        for n in range(info["frames"]):
            image.seek(n)
            image.load()
        return info


def materialize(src, dest, digest):
    """优先 APFS 写时复制，禁止硬链接和跨仓软链接。"""
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            staged = Path(tmp) / dest.name
            if sys.platform != "darwin" or ctypes.CDLL(None).clonefile(
                    os.fsencode(src), os.fsencode(staged), 0) != 0:
                shutil.copyfile(src, staged)
            staged.chmod(0o400)
            if sha(staged) != digest:
                raise ValueError(f"写入校验失败 {src}")
            os.replace(staged, dest)
    if dest.is_symlink() or sha(dest) != digest:
        raise ValueError(f"库内对象不匹配 {dest}")


def publish(vault, rows, objects):
    vault.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = vault / "snapshots"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=vault) as tmp:
        folder = Path(tmp) / "snapshot"
        folder.mkdir()
        entries = {"objects.jsonl": objects, "sources.jsonl": rows}
        sums = {}
        for name, items in entries.items():
            path = folder / name
            with path.open("w", encoding="utf-8") as out:
                for item in items:
                    out.write(encode(item))
            sums[name] = sha(path)
        identity = hashlib.sha256(encode(sums).encode()).hexdigest()
        lock = dict(schema="assert.assets.v1", id=identity, files=sums, objects=len(objects),
                    sources=len(rows), bytes=sum(x["bytes"] for x in objects),
                    quarantine=sum(x["integrity"] == "quarantine" for x in objects))
        (folder / "complete.json").write_text(encode(lock), encoding="utf-8")
        target = base / identity
        if target.exists():
            if any(sha(target / f.name) != sha(f) for f in folder.iterdir()):
                raise ValueError("已存在的同版快照被改写")
        else:
            folder.rename(target)
    return lock


def ingest(plan, root, vault, parent=None):
    refs = defaultdict(list)
    rows = []
    existing = {}
    if parent:
        rows, prior = read_snapshot(vault, parent)
        existing = {a["sha256"]: a for a in prior}
    seen = {r["path"]: r for r in rows}
    with plan.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            path = safe(root, row["path"])
            digest = row["sha256"]
            if not re.fullmatch("[0-9a-f]{64}", digest) or sha(path) != digest:
                raise ValueError(f"源文件哈希不符 {path}")
            if row["path"] in seen:
                if seen[row["path"]] != row:
                    raise ValueError("来源路径重复，变更请使用新批次前缀")
                continue
            seen[row["path"]] = row
            refs[digest].append((path, row))
            rows.append(row)
    if not rows:
        raise ValueError("空计划")
    for digest, group in sorted(refs.items()):
        if digest in existing:
            continue
        path, _ = min(group, key=lambda pair: (pair[1]["role"] in ("mirror", "unlisted"), str(pair[0])))
        suffix = path.suffix.lower()
        if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".avif", ".tif", ".tiff", ".bmp"}:
            raise ValueError(suffix)
        rel = f"objects/sha256/{digest[:2]}/{digest[2:4]}/{digest}{suffix}"
        dest = safe(vault, rel)
        materialize(path, dest, digest)
        try:
            info = media(dest)
        except (OSError, ValueError, KeyError, ElementTree.ParseError, Image.DecompressionBombError) as exc:
            info = {"integrity": "quarantine", "reason": type(exc).__name__}
        existing[digest] = dict(sha256=digest, path=rel, bytes=dest.stat().st_size, **info)
    return publish(vault, sorted(rows, key=lambda r: r["path"]), [existing[k] for k in sorted(existing)])


def read_snapshot(vault, version):
    if not re.fullmatch("[0-9a-f]{64}", version):
        raise ValueError("快照必须使用完整摘要")
    folder = safe(vault, f"snapshots/{version}")
    lock = json.loads(safe(folder, "complete.json").read_text())
    sums = {n: sha(safe(folder, n)) for n in ("objects.jsonl", "sources.jsonl")}
    if lock["files"] != sums or hashlib.sha256(encode(sums).encode()).hexdigest() != version:
        raise ValueError("快照指纹错误")
    def load(name):
        with (folder / name).open(encoding="utf-8") as stream:
            return [json.loads(line) for line in stream]
    assets, rows = load("objects.jsonl"), load("sources.jsonl")
    for obj in assets:
        if sha(safe(vault, obj["path"])) != obj["sha256"]:
            raise ValueError(f"对象损坏 {obj['sha256']}")
    if {a["sha256"] for a in assets} != {r["sha256"] for r in rows}:
        raise ValueError("清单与对象不一致")
    return rows, assets


def enrich(plan, vault, parent):
    """在不修改父快照和对象文件的前提下，为既有来源记录回填缺失的元数据并发布新快照。"""
    rows, objects = read_snapshot(vault, parent)
    by_path = {r["path"]: r for r in rows}
    allowed_fields = ("rights", "source", "image_url", "credit", "original", "verification")
    updated = 0
    with plan.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            patch = json.loads(line)
            p = patch.get("path")
            digest = patch.get("sha256")
            if p not in by_path:
                raise ValueError(f"回填目标路径不存在于父快照: {p}")
            target = by_path[p]
            if target["sha256"] != digest:
                raise ValueError(f"回填目标 sha256 不符: {p}")
            for k in ("role", "pack"):
                if k in patch and patch[k] != target.get(k):
                    raise ValueError(f"禁止修改不可变字段 {k}: {p}")
            changed = False
            for k in allowed_fields:
                if k not in patch or patch[k] is None:
                    continue
                cur_val = target.get(k)
                if cur_val is None or cur_val == "":
                    target[k] = patch[k]
                    changed = True
                elif cur_val != patch[k]:
                    raise ValueError(f"禁止覆盖已有非空字段 {k} ({p}): {cur_val!r} vs {patch[k]!r}")
            if changed:
                updated += 1
    if updated == 0:
        raise ValueError("回填计划未产生任何有效元数据更新")
    return publish(vault, sorted(rows, key=lambda r: r["path"]), objects)


def export_subset(vault, version, selection, out):
    """受控归档恢复。仅按显式来源路径清单导出，无关来源记录不随包发送。"""
    rows, assets = read_snapshot(vault, version)
    wanted = set(selection.read_text().splitlines())
    subset = [r for r in rows if r["path"] in wanted]
    if not wanted or len(subset) != len(wanted) or out.resolve() == vault.resolve():
        raise ValueError("空清单、未知来源或输出目录与源库相同")
    selected = {r["sha256"] for r in subset}
    assets = [a for a in assets if a["sha256"] in selected]
    for obj in assets:
        materialize(safe(vault, obj["path"]), safe(out, obj["path"]), obj["sha256"])
    return publish(out, subset, assets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=Path(__file__).resolve().parents[1] / "vault")
    commands = parser.add_subparsers(required=True, dest="cmd")
    imp = commands.add_parser("ingest")
    imp.add_argument("--plan", type=Path, required=True)
    imp.add_argument("--root", type=Path, required=True)
    imp.add_argument("--parent")
    enr = commands.add_parser("enrich")
    enr.add_argument("--plan", type=Path, required=True)
    enr.add_argument("--parent", required=True)
    commands.add_parser("verify").add_argument("version")
    subset = commands.add_parser("export")
    subset.add_argument("version")
    subset.add_argument("--selection", type=Path, required=True)
    subset.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.cmd == "ingest":
        result = ingest(args.plan, args.root, args.vault, args.parent)
    elif args.cmd == "enrich":
        result = enrich(args.plan, args.vault, args.parent)
    elif args.cmd == "verify":
        rows, objects = read_snapshot(args.vault, args.version)
        result = dict(id=args.version, sources=len(rows), verified=len(objects))
    else:
        result = export_subset(args.vault, args.version, args.selection, args.out)
    print(encode(result), end="")


if __name__ == "__main__":
    main()
