# Project Agent Guidelines

## Release & Version Bump Policy
Whenever bumping the version of `flac-organizer` (updating `flac_organizer/__init__.py`, `pyproject.toml`, `flac_organizer/config.py`, and `README.md`), **automatically update GitHub without asking for confirmation**:

1. Run the full test suite (`python3 -m pytest -v tests`) and verify `flac-organize --version`.
2. Commit all changes to `main` and push source code to `origin main`.
3. Create and push an annotated Git tag matching the new version (`git tag -a vX.Y.Z -m "vX.Y.Z: <summary>" && git push origin vX.Y.Z`).
4. Create a GitHub Release for that tag (`gh release create vX.Y.Z --title "vX.Y.Z" --notes "<changelog>"`).
5. Never modify the `apt-get install` layer in `Dockerfile` unnecessarily so Synology NAS Docker builds remain cached and fast.
