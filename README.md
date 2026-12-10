# AutoLoop

AutoLoop coordinates agent work from task intake and approval through execution, acceptance, and delivery tracking.

- `engine/` contains the Python task ledger, scheduler, acceptance logic, workspace contracts, and tests.
- `workbench/` contains the AutoLoop source changes and tests for an unofficial workbench based on T3 Code. It is not affiliated with or endorsed by T3 Tools.

## Development

Engine requires Python 3.12 or newer. From `engine/`, run `uv sync` and `uv run pytest`.

To prepare the workbench, run the following from the repository root. The script fetches the pinned source from [T3 Code v0.1.15](https://github.com/pingdotgg/t3code/releases/tag/v0.1.15) into a new directory and applies the AutoLoop source overlay.

```sh
mkdir -p .build
bash workbench/materialize.sh .build/t3
cd .build/t3
vp install --frozen-lockfile
vp run --filter @t3tools/web build
vp run --filter t3 build:bundle
```

The generated checkout uses the Node.js and package manager versions pinned by T3 Code. Upstream license and trademark notices are included in `workbench/`. The initial local source revisions were AutoLoop Engine `98e23df` and the AutoLoop workbench `e36e7fbc`.
