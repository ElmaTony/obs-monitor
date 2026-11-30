# Building OBS Monitor 2.3.4

Use native Windows Python 3.12 of the target architecture (x64 or ARM64), Node.js 22+, and Inno Setup 7.1.1.

    python -m pip install -r requirements-build.txt
    python -B scripts/build_release.py --arch x64 --iscc "C:/Path/To/ISCC.exe"
    python -B scripts/smoke_release.py --directory release --arch x64

For ARM64, use native ARM64 Python and replace x64 with arm64. Output files are written to release/. The source archive includes all build inputs and excludes personal settings, credentials and recordings.
Application source commit: eb2d9bbd7e29787756bbe5100d4bc54059b94ef1