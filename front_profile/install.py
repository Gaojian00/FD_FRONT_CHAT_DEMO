"""Install the opt-in Demo prompt alongside the deployed Front V4 serving code."""
import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
profile = Path(__file__).with_name("profile.json").read_bytes()
json.loads(profile)
changes = {
    "protocol.py": [
        ("def __init__(self, tokenizer, allowed=None):", "def __init__(self, tokenizer, allowed=None, system=SYSTEM):"),
        ("content=SYSTEM + compact(self.prompt_catalog)", "content=system + compact(self.prompt_catalog)"),
    ],
    "serve.py": [
        ("    app = FastAPI()", '''    from pathlib import Path
    from protocol import FUNCTIONS, SYSTEM
    profile = json.loads(Path(__file__).with_name("fd_demo_profile.json").read_bytes())
    for spec in profile["functions"]:
        FUNCTIONS[spec["name"]] = dict(name=spec["name"], description=spec["description"], parameters=spec["inputSchema"])
    demo_codec = Codec(codec.tokenizer, allowed=(*codec.allowed, *(s["name"] for s in profile["functions"])),
                       system=profile["instructions"] + SYSTEM)
    app = FastAPI()'''),
        ("session = build_runtime_session(codec, engine", '''selected = demo_codec if websocket.headers.get("x-front-profile") == "fd-demo" else codec
        session = build_runtime_session(selected, engine'''),
    ],
}
outputs = {"fd_demo_profile.json": profile}
for name, edits in changes.items():
    path = root / name
    source = path.read_text()
    for old, new in edits:
        if new in source:
            continue
        if source.count(old) != 1:
            sys.exit(f"unsupported deployment: {name}")
        source = source.replace(old, new)
    compile(source, str(path), "exec")
    outputs[name] = source.encode()
for name, data in outputs.items():
    dest = root / name
    if dest.exists() and dest.read_bytes() == data:
        continue
    tmp = dest.with_suffix(dest.suffix + ".installing")
    tmp.write_bytes(data)
    tmp.chmod(0o600)
    os.replace(tmp, dest)
