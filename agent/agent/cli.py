"""Test entry point: ask / status / approve / reject / reply.

Installed as /usr/local/bin/{ask,status,approve,reject,reply} symlinks.
All commands call the same db/orchestration layer as the Telegram channel.
"""
import json
import os
import sys

from . import db


def _usage():
    print("usage: ask <text> | status [id] | approve <id> | reject <id> <reason> | reply <id> <text>",
          file=sys.stderr)


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    known = {"ask", "status", "approve", "reject", "reply"}
    prog = os.path.basename(argv[0])
    if prog in known:
        cmd = prog
        args = argv[1:]
    elif len(argv) >= 2 and argv[1] in known:
        cmd = argv[1]
        args = argv[2:]
    else:
        _usage()
        return 2

    try:
        db.init_db()
        if cmd == "ask":
            text = " ".join(args).strip()
            if not text:
                print("ask requires task text", file=sys.stderr)
                return 2
            tid = db.create_task(text, source="human")
            print(tid)
            return 0
        if cmd == "status":
            if args:
                task = db.get_task(args[0], full=True)
                if task is None:
                    print(json.dumps({"error": f"task {args[0]} not found"}, ensure_ascii=False), file=sys.stderr)
                    return 1
                print(json.dumps(task, ensure_ascii=False, indent=2))
            else:
                print(json.dumps(db.list_tasks(), ensure_ascii=False, indent=2))
            return 0
        if cmd == "approve":
            if len(args) < 1:
                print("approve requires task id", file=sys.stderr)
                return 2
            task = db.approve_task(args[0])
            print(json.dumps(task, ensure_ascii=False, indent=2))
            return 0
        if cmd == "reject":
            if len(args) < 2:
                print('reject requires task id and reason: reject <id> "<reason>"', file=sys.stderr)
                return 2
            task = db.reject_task(args[0], " ".join(args[1:]))
            print(json.dumps(task, ensure_ascii=False, indent=2))
            return 0
        if cmd == "reply":
            if len(args) < 2:
                print('reply requires task id and text: reply <id> "<text>"', file=sys.stderr)
                return 2
            task = db.reply_task(args[0], " ".join(args[1:]))
            print(json.dumps(task, ensure_ascii=False, indent=2))
            return 0
        _usage()
        return 2
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
