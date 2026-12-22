# Local development

You need Git, Python 3.12+, [uv](https://docs.astral.sh/uv/) and [makeapp](https://pypi.org/project/makeapp/) (`>=2.3,<3.0`). Sanea’s interface tests require Node.js 18+. Read [IDLE.md](https://github.com/sanecmp/saneinteg/blob/main/IDLE.md) before contributing.

## Run locally

```bash
git clone https://github.com/sanecmp/saneinteg.git
cd saneinteg
./repoutil.sh init
uv run --python 3.12 run.py develop
```

Open [http://127.0.0.1:18000/](http://127.0.0.1:18000/) and use `demo` for both username and password. Press Ctrl+C to stop.

The script installs the commands with `ma up --tool` and connects Sanea and Sanex without starting system services. Set ports and directories in `.env`. By default, the script removes temporary data on exit.

## Sanelib

To use the protocol library in a separate Python 3.12+ project, run `uv add sanecmp-sanelib`. For example, Sanex reports which configuration it has applied using `config_ident`:

```python
from sanelib.protocol import SyncRequest, encode_sync_request, parse_sync_request

request = SyncRequest(hostname="home", version="0.1.0", config_ident=42, command_results=())
message = encode_sync_request(request)
print(parse_sync_request(message).config_ident)  # 42
```

Use the component revisions pinned by `./repoutil.sh init`. Check them with `./repoutil.sh status`.

## Sanea installation and updates

UMA runs `sanea bootstrap` on first install and `sanea update-after` after each update. Both apply migrations and refresh static files and local hosts. Only `bootstrap` prompts for an administrator if none is active.

## Checks and tests

In `components/sanea`, `components/sanex` or `components/sanelib`, run `ma tools` once to set up the development tools. Then run the component’s Python tests:

```bash
ma tests
```

For style checks, use `ma style` (it applies fixes). Run these checks separately: in makeapp 2.6, `ma check` also expects a local MkDocs project, but the components share one guide.

Sanea’s JavaScript tests run separately with `node --test tests/javascript/*.mjs`. For cross-component checks, use `./run.py tests` and `./run.py wheel` from the integration repository root.

## Documentation

With MkDocs, Material for MkDocs and `mkdocs-navsorted-plugin` installed, build the shared guide from the repository root:

```bash
ma docs --build
```

Use `ma docs` to preview the guide in a browser or `ma docs check` to check external links. The `navsorted` plugin orders sections and pages by their numeric prefixes in `docs/`. Include the prefixes in Markdown links.

## Website

The [project website](https://sanecmp.github.io/) is published separately from the website repository’s `main` branch. To preview it locally:

```bash
python3 -m http.server 8080 --bind 127.0.0.1 --directory components/landing
```

Check both the [English](http://127.0.0.1:8080/?lang=en) and [Russian](http://127.0.0.1:8080/?lang=ru) versions.
