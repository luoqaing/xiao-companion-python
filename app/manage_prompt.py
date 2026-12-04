"""Local prompt release utility; keep administration off the student HTTP API."""

import argparse
from pathlib import Path

from .core import Store


def main():
    parser=argparse.ArgumentParser(description="Manage versioned prompts")
    sub=parser.add_subparsers(dest="action",required=True)
    sub.add_parser("current")
    create=sub.add_parser("create")
    create.add_argument("file",type=Path)
    publish=sub.add_parser("publish")
    publish.add_argument("version",type=int)
    args=parser.parse_args()
    store=Store()
    if args.action=="current":
        prompt=store.active_prompt()
        print(f"active version: {prompt['id']}\n{prompt['body']}")
    elif args.action=="create":
        print(f"draft version: {store.create_prompt(args.file.read_text(encoding='utf-8'))}")
    else:
        store.publish_prompt(args.version)
        print(f"published version: {args.version}")


if __name__=="__main__":
    main()
