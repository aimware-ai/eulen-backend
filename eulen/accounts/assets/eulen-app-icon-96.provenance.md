# `eulen-app-icon-96.png` — provenance

The app icon every account email carries inline (`eulen/accounts/account_email.py`, `APP_ICON`;
architecture §32.115). It is shown at 48 × 48 px and stored at twice that, 96 × 96, per the
frontend's `docs/design/components/AuthEmail.md` §3.

| | |
|---|---|
| Source | `eulen-frontend/docs/design/brand/eulen-app-icon.svg` |
| Source commit | eulen-frontend `3a8a831` (the file was last changed there in `3a8a831`) |
| Source SHA-256 | `d279cd38138f66ea2130bf131a619e8d2eb13916e12a98f65fa6467f70f4c979` |
| Tool | Google Chrome 158.0.8127.108, headless: `--headless=new --disable-gpu --hide-scrollbars --force-device-scale-factor=1 --default-background-color=00000000 --window-size=96,96 --screenshot`, on a page holding only `<img src="eulen-app-icon.svg" width="96" height="96">` with a transparent background |
| Rasterized | 2026-12-17 |
| Result | PNG, 96 × 96, RGBA; the tile `#0035D0` (Royal Blue), the mascot `#FAF9F7` (Ivory) with its two eyes as upright capsules, the four corners outside the tile's 229/1024 radius fully transparent — read back pixel by pixel and looked at before it was committed |
| Result SHA-256 | `7b694964d3137992314abf4a52db772f48470940179deab4c3ddb2940dbd802a` |

`tests/eulen/accounts/test_account_email.py` holds the file to this record: its digest, its PNG
signature and its 96 × 96 size. If the brand icon changes, rasterize the new SVG the same way,
replace the file, and update every row above in the same commit.
