# PKL-Apps CLI

A lightweight command-line client for `pkl.smkn1wonosobo.sch.id`. Submit attendance and manage daily internship journals from Termux (Android) or a desktop terminal.

> This is an unofficial client. Changes to the portal may break it.

## Features

- **Session persistence:** logs in with CSRF protection, caches cookies in `~/.pkl_cookies.json`, and re-authenticates when the session expires.
- **Attendance:** reads device location via `termux-location` and captures a selfie via `termux-camera-photo`.
- **Photo review:** preview and retake photos without reacquiring the GPS location.
- **Image processing:** with Pillow installed, resizes to a maximum of 800×800, applies EXIF orientation, strips metadata, and encodes as JPEG (quality 70).
- **Journal management:** create, list, edit, and delete entries.

## Installation

Clone the repository (or download the latest archive from **Releases**):

```bash
git clone [https://github.com/](https://github.com/)<username>/<repo-name>.git
cd <repo-name>
### Termux (Android)

1. Install the **Termux:API** app from the same source as Termux (F-Droid or GitHub).
2. Install the packages:

   ```bash
   pkg update
   pkg install python python-pillow termux-api
   pip install requests
   ```

3. Grant **Camera** and **Location** permissions to Termux:API. Setting its battery usage to **Unrestricted** is recommended.
4. Allow image viewers to open the preview:

   ```bash
   mkdir -p ~/.termux
   echo "allow-external-apps = true" >> ~/.termux/termux.properties
   termux-reload-settings
   ```

   > **Security note:** this also lets apps holding the *Run commands in Termux* permission execute commands. Grant that permission only to apps you trust.

### Desktop

```bash
pip install requests Pillow
```

Camera and GPS capture require Termux. On desktop, provide `--foto`, `--lat`, and `--lng`.

## Configuration

Create a `.env` file in the same directory as `pkl.py`:

```env
PKL_USERNAME=your_username
PKL_PASSWORD=your_password
PKL_CAMERA_ID=1

# Optional fallback when live location is unavailable
# PKL_DEFAULT_LAT=
# PKL_DEFAULT_LNG=
```

Keep sensitive and temporary files out of version control by adding them to `.gitignore`:

```gitignore
.env
preview_absen.jpg
__pycache__/
```

## Usage

### Check status

```bash
python pkl.py status
```

Shows today's clock-in and clock-out times and this month's journal count.

> `Status: Hadir` is a default value. Attendance is recorded only when `Clock-In` is no longer `00:00:00`.

### Attendance

Test the camera and location without submitting:

```bash
python pkl.py absen masuk --dry-run
```

Submit attendance:

```bash
python pkl.py absen masuk    # clock in
python pkl.py absen pulang   # clock out
```

After the preview, choose `y` to continue, `r` to retake, or `n` to cancel.

| Option | Description |
| --- | --- |
| `--dry-run` | Run the full flow without submitting attendance |
| `--foto <path>` | Use an existing image (retake is disabled) |
| `--camera <id>` | Select the camera (`1` front, `0` rear) |
| `--lat <value> --lng <value>` | Set coordinates manually; use your actual location |
| `--no-preview` | Do not open the image viewer |
| `--force` | Bypass the client-side attendance checks |
| `-y`, `--yes` | Submit without review or confirmation |

### Journals

```bash
# Interactive entry (default command)
python pkl.py
python pkl.py jurnal -d 2026-12-12

# Non-interactive entry
python pkl.py add -k "Activity" -r "Result" -d 2026-12-12

# List entries
python pkl.py list
python pkl.py list -m 2026-12

# Edit an entry
python pkl.py edit <ID> -k "Updated activity" -r "Updated result" -d 2026-12-12

# Delete an entry
python pkl.py delete <ID>
```

> **Important:** `edit` uses today's date when `-d` is omitted. Always pass the entry's original date to keep it unchanged.

## Troubleshooting

| Problem | Solution |
| --- | --- |
| Preview cannot be opened | Complete step 4 of the Termux installation |
| Location cannot be acquired | Check that GPS is on and Termux:API has Location permission |
| Camera capture fails | Check Camera permission and the camera ID |
| Authentication fails | Verify `PKL_USERNAME` and `PKL_PASSWORD` |
