"""Build locally from pinned, offline wheels. Never send the project to Docker."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("use a fresh output path")
    wheels = {sha256(p.read_bytes()).hexdigest(): p for p in args.wheels.glob("*.whl")}
    images = {}
    for name in ("django", "sympy"):
        with TemporaryDirectory() as folder:
            context = Path(folder)
            (context / "wheels").mkdir()
            for file in ("Dockerfile", "sitecustomize.py"):
                shutil.copyfile(HERE / file, context / file)
            lock = HERE / (name + ".lock")
            shutil.copyfile(lock, context / "requirements.lock")
            for line in lock.read_text().splitlines():
                digest = line.split("--hash=sha256:")[1]
                if digest not in wheels:
                    parser.error("missing locked wheel for " + line.split()[0])
                shutil.copyfile(wheels[digest], context / "wheels" / wheels[digest].name)
            recipe = sha256(b"".join((context / p).read_bytes() for p in
                                      ("Dockerfile", "requirements.lock", "sitecustomize.py"))).hexdigest()
            subprocess.run(["docker", "build", "--network=none", "--label", "cogent.recipe=" + recipe,
                            "--iidfile", str(context / "image.id"), str(context)], check=True)
            images[name] = (context / "image.id").read_text().strip()
    with args.output.open("x") as stream:
        json.dump(images, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
