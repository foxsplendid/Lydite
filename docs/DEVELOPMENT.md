# Development Workflow

How changes to Lydite are branched, verified, and released.

## Branches

| Branch | Purpose |
| --- | --- |
| `main` | Public release branch; receives verified merges and annotated version tags. |
| `develop` | Integration branch for ongoing engineering work. |
| `feat/<topic>`, `fix/<topic>`, `refactor/<topic>`, `docs/<topic>` | Focused topic branches merged via `--no-ff`. |

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `ci:`, `chore:`). Keep commit summaries concise and factual.

## Pre-Merge Verification Checklist

Run the full verification suite locally before merging into `develop` or `main`:

```bash
python -m compileall -q lydite eval tests
python -m unittest discover -s tests -v
python eval/continuity_eval.py
python eval/ablation_runner.py --include-m4-plus
python -B browser-capture/tests/test_extension.py
python tools/check_public_tree.py
```

- Every behavior fix must include a deterministic regression test in `tests/`.
- Evaluation scripts (`eval/continuity_eval.py` and `eval/ablation_runner.py`) operate strictly inside isolated temporary directories and never read real user stores or agent logs.
- Package version must stay synchronized across `lydite/__init__.py` and `pyproject.toml`.
