"""核对本地源资料的内容与清单。"""
import argparse
from hashlib import sha256
import json
from pathlib import Path


def check_sources(directory):
    directory = directory.resolve()
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    for name, expected in sorted(manifest["files"].items()):
        path = (directory / name).resolve()
        if not path.is_relative_to(directory):
            raise ValueError(f"资料路径超出目录：{name}")
        data = path.read_text(encoding="utf-8")
        if sha256(data.encode("utf-8")).hexdigest() != expected:
            raise ValueError(f"资料校验失败：{name}")
        if path.suffix == ".json":
            json.loads(data)
        yield name


def main():
    parser = argparse.ArgumentParser(description="清点本地源资料")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    for name in check_sources(args.directory):
        print(name)


if __name__ == "__main__":
    main()
