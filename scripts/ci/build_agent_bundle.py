"""Build an explicit, closed release document bundle and its public tool schemas."""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from lvjiang.apps.yysls.core.agent.catalog import tool_catalog  # noqa: E402
from lvjiang.apps.yysls.core.agent.documents import AGENT_DOCUMENT_LAYOUT  # noqa: E402
from lvjiang.apps.yysls.core.agent.service import AgentService  # noqa: E402
from lvjiang.core.ai.agent_docs import AgentDocuments  # noqa: E402
from lvjiang.core.ai.agent_mcp import (  # noqa: E402
    create_mcp_server,
    is_mcp_server_available,
)
from lvjiang.runtime.plugins.loader import load_core_plugins, plan_plugins  # noqa: E402


def _ensure_mcp_server_plugin() -> None:
    if is_mcp_server_available():
        return
    plugin_dir = ROOT / "plugins" / "mcp_server"
    if not plugin_dir.is_dir():
        raise RuntimeError(f"构建工具 Schema 需要 mcp_server 插件目录：{plugin_dir}")
    plan = plan_plugins([f"mcp_server@{plugin_dir}"], environment="desktop")
    load_core_plugins(plan)

def build_bundle(output: Path, *, archive: Path | None = None) -> dict:
    _ensure_mcp_server_plugin()
    source_root = ROOT / "docs"
    output.mkdir(parents=True, exist_ok=True)
    service = AgentService(ROOT, dispatch=lambda *_args: {})
    server = create_mcp_server(tool_catalog(service, AgentDocuments(output, AGENT_DOCUMENT_LAYOUT)), instructions="律匠公开工具")
    schemas = json.dumps(server.list_tool_schemas(), ensure_ascii=False, indent=2)
    schema_path = output / AGENT_DOCUMENT_LAYOUT.schema_path
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    # The manifest hashes these exact UTF-8 bytes; Windows text I/O must not add CRLF.
    schema_path.write_bytes((schemas + "\n").encode("utf-8"))
    source = AgentDocuments(source_root, AGENT_DOCUMENT_LAYOUT, source_mode=True,
                            schema_provider=lambda: schemas + "\n")
    manifest = source.list_docs()
    documents = manifest["documents"]
    for entry in documents:
        if entry["id"] == "tool-schema":
            continue
        target = output / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((source_root / entry["path"]).read_bytes())
    (output / AGENT_DOCUMENT_LAYOUT.manifest).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    allowed = {d["path"] for d in documents} | {AGENT_DOCUMENT_LAYOUT.manifest}
    unexpected = [p for p in output.rglob("*") if p.is_file() and p.relative_to(output).as_posix() not in allowed]
    if unexpected:
        raise ValueError("输出目录含清单外文件，请使用新的空目录")
    if archive is not None:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
            for name in sorted(allowed):
                package.write(output / name, "docs/" + name)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--zip", dest="archive", type=Path)
    args = parser.parse_args()
    result = build_bundle(args.output, archive=args.archive)
    print(f"Agent bundle: v{result['version']}, {len(result['documents'])} documents/schemas")


if __name__ == "__main__":
    main()
