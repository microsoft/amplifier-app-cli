"""Compose shared finite protocol fixture with a valid official Skills manifest."""
import hashlib
import json
import os
import runpy
import sys

Peer = runpy.run_path(os.environ["AMPLIFIER_MCP_TEST_PEER"])["Peer"]
ROOT = "skill://demo/SKILL.md"
FILES = {ROOT: b"---\nname: demo\ndescription: Demo\n---\nRead references/help.md.\n",
         "skill://demo/references/help.md": b"Helpful reference\r\n"}
ENTRY = {"uri": ROOT, "frontmatter": {"name": "demo", "description": "Demo"},
         "resources": [{"uri": uri, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
                       for uri, data in FILES.items()]}


class SkillsPeer(Peer):
    def handle(self, request):
        method = request.get("method")
        data = None
        if method == "skills/list":
            data = {"skills": [ENTRY]}
        elif method == "skills/get":
            data = {"skill": ENTRY}
        elif method == "resources/read" and request["params"]["uri"] in FILES:
            uri = request["params"]["uri"]
            data = {"contents": [{"uri": uri, "text": FILES[uri].decode("utf-8"), "mimeType": "text/markdown"}]}
        if data is not None:
            self.requests.append(request)
            return [{"jsonrpc": "2.0", "id": request["id"], "result": {
                "resultType": "complete", "ttlMs": 300000, "cacheScope": "private", **data}}], False
        return super().handle(request)


if __name__ == "__main__":
    peer = SkillsPeer()
    for line in sys.stdin:
        messages, hold = peer.handle(json.loads(line))
        for message in messages:
            print(json.dumps(message), flush=True)
