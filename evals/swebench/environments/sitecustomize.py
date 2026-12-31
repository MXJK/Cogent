"""Image-only observer. Record calls from public tests into workspace modules.

The host gives one process a fresh marker and a bounded set of target paths.
Child interpreters and uninstrumented commands have no marker. This is a
diagnostic for cooperative tests, not an attestation against malicious Python.
"""
import os


def _observe(marker):
    import atexit
    import hashlib
    import json
    import sys

    prefix = "/workspace/"
    targets = {prefix + p for p in json.loads(os.environ.pop("COGENT_TARGETS"))}
    seen = {}
    pid = os.getpid()

    def digest(path):
        if os.path.realpath(path) != path or not path.startswith(prefix):
            return None
        with open(path, "rb") as src:
            return hashlib.sha256(src.read()).hexdigest()

    def profile(frame, event, arg):
        if event != "call":
            return
        path = frame.f_code.co_filename
        if path not in targets or frame.f_code.co_name == "<module>":
            return
        spec = frame.f_globals.get("__spec__")
        if frame.f_globals.get("__file__") != path or getattr(spec, "origin", None) != path:
            return
        parent = frame.f_back
        while parent is not None:
            test = parent.f_code.co_filename
            if (parent.f_code.co_name.startswith("test") and test.startswith(prefix)
                    and parent.f_globals.get("__file__") == test
                    and os.path.basename(test).startswith("test") and test.endswith(".py")):
                try:
                    seen[path[len(prefix):]] = [digest(path), test[len(prefix):], digest(test)]
                    targets.discard(path)
                except OSError:
                    pass
                break
            parent = parent.f_back

    def finish():
        if os.getpid() == pid and sys.getprofile() is profile:
            sys.setprofile(None)
            data = json.dumps(seen, separators=(",", ":"))
            os.write(2, ("\n" + marker + data + "\n").encode())

    atexit.register(finish)
    sys.setprofile(profile)


_marker = os.environ.pop("COGENT_TRACE_ID", "")
if _marker:
    _observe(_marker)
