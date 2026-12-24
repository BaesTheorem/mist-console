"""A stand-in for `python -m snpen stream`, for tests of sketch.PenHub.

It speaks the engine's line protocol on stdout and takes the engine's commands
on stdin, plus three commands that only tests send: {"emit": [lines]},
{"crash": code} and {"silent": true} (take a grab and never answer). It ends
on end of input, as the engine does.
"""
import json
import sys

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-page" * 4


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    if "--die" in sys.argv:
        sys.stderr.write("could not reach 10.1.2.3:5555\n")
        return 4
    if "--no-hello" not in sys.argv:
        out({"k": "hello", "transport": "usb", "model": "Supernote A5 X",
             "page": {"w_mm": 157.25, "h_mm": 209.67, "aspect": 0.75}, "pressure_max": 4095, "tilt": True})
    else:
        out({"k": "status", "state": "waiting", "detail": "no answer from 192.168.7.9:5555 (SN100ABCDEFGH)"})
    silent = False
    for line in sys.stdin:
        try:
            cmd = json.loads(line)
        except ValueError:
            continue
        if "emit" in cmd:
            for obj in cmd["emit"]:
                out(obj)
        if "crash" in cmd:
            return int(cmd["crash"])
        if cmd.get("silent"):
            silent = True
        if "tablet" in cmd:
            out({"k": "tablet", "on": bool(cmd["tablet"]), "orient": cmd.get("orient", "landscape-left")})
        if cmd.get("grab") and not silent:
            if cmd.get("fail"):
                out({"k": "error", "detail": "RuntimeError: no device link", "id": cmd.get("id")})
            else:
                with open(cmd["grab"], "wb") as f:
                    f.write(PNG)
                out({"k": "grabbed", "path": cmd["grab"], "w": 1404, "h": 1872, "ms": 5, "id": cmd.get("id")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
