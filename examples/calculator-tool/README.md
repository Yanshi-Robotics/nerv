# Calculator Tool Example

Minimal standalone MCP tool node demonstrating how to expose custom read-only tools to NERV without coupling them to the core platform package.

## Run standalone

```bash
PYTHONPATH=examples/calculator-tool python3 -m calculator_tool --host 127.0.0.1 --port 8120
```

## Register with NERV

Point `NERV_REGISTRY_PATHS` at this directory so NERV discovers `tools/calculator/tool.yaml` (`tool.yaml` configures `env.PYTHONPATH: "{tool_dir}/../.."` automatically for `Launcher.ensure_tool`, or you can set `url:` to attach to an already-running node):

```bash
NERV_REGISTRY_PATHS=/path/to/NERV/examples/calculator-tool nerv registry
```
