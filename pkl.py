#!/usr/bin/env python3
"""Lightweight CLI client for PKL SMKN 1 Wonosobo (Attendance & Daily Journal)."""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from requests.utils import cookiejar_from_dict, dict_from_cookiejar

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

BASE_URL = "https://pkl.smkn1wonosobo.sch.id"
WIB = timezone(timedelta(hours=7), name="WIB")
APP_DIR = Path(__file__).resolve().parent
ENV_PATH = APP_DIR / ".env"
PREVIEW_PATH = APP_DIR / "preview_absen.jpg"
COOKIE_PATH = Path.home() / ".pkl_cookies.json"
REQUEST_TIMEOUT = 30
LOCATION_TIMEOUT = 8
MAX_IMAGE_DIM = 800
JPEG_QUALITY = 70


class WIBFormatter(logging.Formatter):
    """Formats log timestamps consistently in Asia/Jakarta (WIB)."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=WIB)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S WIB")


def configure_logging() -> logging.Logger:
    logger = logging.getLogger("pkl")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(WIBFormatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    return logger


log = configure_logging()


def load_dotenv(path: Path = ENV_PATH) -> None:
    """Loads KEY=VALUE pairs from a local .env file without overriding existing env vars."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class GeoPoint:
    """Represents device GPS coordinates."""

    lat: float
    lng: float
    accuracy_m: float | None = None
    source: str = "unknown"


@dataclass(frozen=True)
class AttendanceStatus:
    """Current daily attendance state parsed from the student dashboard."""

    status: str
    clock_in: str
    clock_in_note: str
    clock_out: str
    clock_out_note: str

    @property
    def has_clocked_in(self) -> bool:
        return bool(self.clock_in) and self.clock_in != "00:00:00"

    @property
    def has_clocked_out(self) -> bool:
        return bool(self.clock_out) and self.clock_out != "00:00:00"


@dataclass(frozen=True)
class JournalEntry:
    """Represents a single daily journal record."""

    journal_id: str
    date_label: str
    activity: str
    result: str
    status: str


class LocationResolver:
    """Resolves device coordinates via CLI flags, Termux:API, or configured fallback."""

    LOCATION_STRATEGIES: tuple[tuple[str, str], ...] = (
        ("gps", "once"),
        ("network", "once"),
        ("network", "last"),
        ("gps", "last"),
    )

    @staticmethod
    def resolve(lat: float | None, lng: float | None) -> GeoPoint:
        if lat is not None and lng is not None:
            return GeoPoint(lat=lat, lng=lng, source="cli_flag")

        if shutil.which("termux-location"):
            for provider, request_mode in LocationResolver.LOCATION_STRATEGIES:
                point = LocationResolver._query_termux_location(provider, request_mode)
                if point is not None:
                    return point

        env_lat = os.environ.get("PKL_DEFAULT_LAT", "").strip()
        env_lng = os.environ.get("PKL_DEFAULT_LNG", "").strip()
        if env_lat and env_lng:
            return GeoPoint(
                lat=float(env_lat),
                lng=float(env_lng),
                source="env_fallback",
            )

        raise RuntimeError(
            "Unable to acquire GPS coordinates. Verify Termux:API Location permission "
            "is granted or pass --lat and --lng explicitly."
        )

    @staticmethod
    def _query_termux_location(provider: str, request_mode: str) -> GeoPoint | None:
        log.info(
            "Acquiring device location | provider=%s request=%s",
            provider,
            request_mode,
        )
        try:
            proc = subprocess.run(
                ["termux-location", "-p", provider, "-r", request_mode],
                capture_output=True,
                text=True,
                timeout=LOCATION_TIMEOUT,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.warning(
                "Location provider unavailable | provider=%s request=%s reason=%s",
                provider,
                request_mode,
                exc,
            )
            return None

        if proc.returncode != 0 or not proc.stdout.strip():
            return None

        try:
            data = json.loads(proc.stdout)
            lat = float(data["latitude"])
            lng = float(data["longitude"])
            acc = float(data["accuracy"]) if "accuracy" in data else None
            return GeoPoint(
                lat=lat,
                lng=lng,
                accuracy_m=acc,
                source=f"termux_{provider}_{request_mode}",
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None


class MediaProcessor:
    """Captures camera photos via Termux:API, normalizes images, and opens previews."""

    @staticmethod
    def capture_or_load(
        photo_path: str | None,
        camera_id: str = "1",
        open_preview: bool = True,
    ) -> tuple[str, float]:
        """Returns (data_url, payload_size_kb) matching browser canvas compression."""
        if photo_path:
            path = Path(photo_path).expanduser().resolve()
            if not path.exists():
                raise FileNotFoundError(f"Photo file not found: {path}")
            data_url, size_kb = MediaProcessor._encode_image(path)
            if open_preview:
                MediaProcessor._launch_viewer(PREVIEW_PATH)
            return data_url, size_kb

        if not shutil.which("termux-camera-photo"):
            raise RuntimeError(
                "termux-camera-photo not found. Install Termux:API or pass --foto <path>."
            )

        fd, tmp_name = tempfile.mkstemp(prefix="pkl_selfie_", suffix=".jpg")
        os.close(fd)
        tmp_path = Path(tmp_name)

        try:
            log.info("Capturing camera photo | camera_id=%s", camera_id)
            proc = subprocess.run(
                ["termux-camera-photo", "-c", str(camera_id), str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
            if (
                proc.returncode != 0
                or not tmp_path.exists()
                or tmp_path.stat().st_size == 0
            ):
                stderr = proc.stderr.strip() or "empty capture output"
                raise RuntimeError(f"Camera capture failed: {stderr}")

            data_url, size_kb = MediaProcessor._encode_image(tmp_path)
            if open_preview:
                MediaProcessor._launch_viewer(PREVIEW_PATH)
            return data_url, size_kb
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _encode_image(path: Path) -> tuple[str, float]:
        if Image is not None and ImageOps is not None:
            with Image.open(path) as img:
                normalized = ImageOps.exif_transpose(img).convert("RGB")
                normalized.thumbnail(
                    (MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS
                )
                buffer = io.BytesIO()
                normalized.save(
                    buffer, format="JPEG", quality=JPEG_QUALITY, optimize=True
                )
                raw_bytes = buffer.getvalue()
        else:
            log.warning(
                "Pillow is not installed; sending raw image without resize/EXIF strip"
            )
            raw_bytes = path.read_bytes()

        try:
            PREVIEW_PATH.write_bytes(raw_bytes)
        except OSError as exc:
            log.warning(
                "Failed to write preview image | path=%s error=%s", PREVIEW_PATH, exc
            )

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        data_url = f"data:image/jpeg;base64,{b64}"
        size_kb = len(raw_bytes) / 1024.0
        return data_url, size_kb

    @staticmethod
    def _launch_viewer(image_path: Path) -> None:
        if not image_path.exists():
            return

        for opener in ("termux-open", "xdg-open", "open"):
            if shutil.which(opener):
                log.info(
                    "Opening image preview | viewer=%s file=%s", opener, image_path.name
                )
                subprocess.run([opener, str(image_path)], check=False)
                return

        log.info("Preview image saved locally | path=%s", image_path)


class PklClient:
    """Stateful HTTP client managing session persistence, attendance, and journals."""

    def __init__(
        self, base_url: str = BASE_URL, cookie_path: Path = COOKIE_PATH
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cookie_path = cookie_path
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
                ),
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/siswa/dashboard",
            }
        )
        self._load_cookies()

    def _load_cookies(self) -> None:
        if not self.cookie_path.exists():
            return
        try:
            data = json.loads(self.cookie_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.session.cookies = cookiejar_from_dict(data)
        except (json.JSONDecodeError, OSError):
            self.cookie_path.unlink(missing_ok=True)

    def _save_cookies(self) -> None:
        try:
            data = dict_from_cookiejar(self.session.cookies)
            self.cookie_path.write_text(json.dumps(data), encoding="utf-8")
            os.chmod(self.cookie_path, 0o600)
        except OSError as exc:
            log.warning("Failed to persist session cookies | error=%s", exc)

    def ensure_authenticated(self, username: str, password: str) -> str:
        """Validates cached session or performs a fresh CSRF login; returns dashboard HTML."""
        dash_resp = self.session.get(
            f"{self.base_url}/siswa/dashboard",
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )
        if dash_resp.status_code == 200 and "/siswa/dashboard" in dash_resp.url:
            return dash_resp.text

        log.info("Session expired or missing; authenticating")
        login_page = self.session.get(
            f"{self.base_url}/auth/login",
            timeout=REQUEST_TIMEOUT,
        )
        csrf_match = re.search(
            r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
            login_page.text,
            re.IGNORECASE,
        )
        if not csrf_match:
            raise RuntimeError("Failed to extract csrf_token from /auth/login")

        auth_resp = self.session.post(
            f"{self.base_url}/auth/proseslogin",
            data={
                "csrf_token": csrf_match.group(1),
                "username": username,
                "password": password,
            },
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )
        if (
            "/siswa/" not in auth_resp.url
            and "auth/logout" not in auth_resp.text.lower()
        ):
            raise RuntimeError(
                "Authentication failed; verify PKL_USERNAME and PKL_PASSWORD"
            )

        self._save_cookies()
        log.info("Authenticated session established")

        if "/siswa/dashboard" in auth_resp.url:
            return auth_resp.text
        refreshed = self.session.get(
            f"{self.base_url}/siswa/dashboard", timeout=REQUEST_TIMEOUT
        )
        return refreshed.text

    @staticmethod
    def parse_attendance(dashboard_html: str) -> AttendanceStatus | None:
        card_match = re.search(
            r'<[^>]*class=["\'][^"\']*js-presensi-card[^"\']*["\'][^>]*>',
            dashboard_html,
            re.IGNORECASE,
        )
        if not card_match:
            return None

        tag = card_match.group(0)

        def attr(name: str, default: str = "") -> str:
            m = re.search(rf'{name}=["\']([^"\']*)["\']', tag, re.IGNORECASE)
            return html_lib.unescape(m.group(1)).strip() if m else default

        return AttendanceStatus(
            status=attr("data-status", "Hadir"),
            clock_in=attr("data-jam-masuk", "00:00:00"),
            clock_in_note=attr("data-ket-masuk", "Belum Disetujui"),
            clock_out=attr("data-jam-pulang", "00:00:00"),
            clock_out_note=attr("data-ket-pulang", "Belum Disetujui"),
        )

    def submit_attendance(
        self,
        attendance_type: str,
        coords: GeoPoint,
        photo_data_url: str,
    ) -> dict[str, Any]:
        payload = {
            "tipe": attendance_type,
            "status": "Hadir",
            "lat": f"{coords.lat:.6f}",
            "lng": f"{coords.lng:.6f}",
            "foto_presensi": photo_data_url,
        }
        resp = self.session.post(
            f"{self.base_url}/siswa/simpanPresensi",
            data=payload,
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    def save_journal(
        self,
        iso_date: str,
        activity: str,
        result: str,
        journal_id: str = "",
    ) -> dict[str, Any]:
        multipart_fields = {
            "id_jurnal": (None, journal_id),
            "tanggal": (None, iso_date),
            "kegiatan": (None, activity),
            "hasil": (None, result),
        }
        resp = self.session.post(
            f"{self.base_url}/siswa/simpanjurnal",
            files=multipart_fields,
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    def delete_journal(self, journal_id: str) -> dict[str, Any]:
        resp = self.session.post(
            f"{self.base_url}/siswa/hapusjurnal",
            data={"id_jurnal": journal_id},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    def list_journals(self, month: str) -> list[JournalEntry]:
        resp = self.session.get(
            f"{self.base_url}/siswa/jurnal",
            params={"bulan": month, "limit": "50"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()

        def clean(fragment: str) -> str:
            text = re.sub(r"<!--.*?-->|<[^>]+>", " ", fragment, flags=re.DOTALL)
            return " ".join(html_lib.unescape(text).split())

        entries: list[JournalEntry] = []
        for row in re.findall(
            r"<tr\b[^>]*>(.*?)</tr>", resp.text, re.DOTALL | re.IGNORECASE
        ):
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
            if len(cells) < 7:
                continue

            # Columns: No, Tanggal, Kegiatan, Hasil, Catatan, Status, Aksi
            id_match = re.search(r"\bJRN\d+\b", row)
            entries.append(
                JournalEntry(
                    journal_id=id_match.group(0) if id_match else "-",
                    date_label=clean(cells[1]),
                    activity=clean(cells[2]),
                    result=clean(cells[3]),
                    status=clean(cells[5]) or "-",
                )
            )
        return entries


def require_credentials() -> tuple[str, str]:
    username = os.environ.get("PKL_USERNAME", "").strip()
    password = os.environ.get("PKL_PASSWORD", "").strip()
    if not username or not password:
        raise RuntimeError(
            "Missing credentials: set PKL_USERNAME and PKL_PASSWORD in environment or .env"
        )
    return username, password


def confirm_prompt(prompt_text: str, auto_yes: bool) -> bool:
    if auto_yes:
        return True
    answer = input(f"{prompt_text} [y/N]: ").strip().lower()
    return answer in ("y", "yes")


def cmd_status(client: PklClient, dashboard_html: str) -> int:
    att = client.parse_attendance(dashboard_html)
    today = datetime.now(WIB)
    entries = client.list_journals(today.strftime("%Y-%m"))

    print(f"Date      : {today.strftime('%Y-%m-%d')} (WIB)")
    if att:
        print(f"Status    : {att.status}")
        print(f"Clock-In  : {att.clock_in} ({att.clock_in_note})")
        print(f"Clock-Out : {att.clock_out} ({att.clock_out_note})")
    else:
        print("Attendance: card not found on dashboard")
    print(f"Journals  : {len(entries)} entries recorded in {today.strftime('%Y-%m')}")
    return 0


def cmd_absen(client: PklClient, dashboard_html: str, args: argparse.Namespace) -> int:
    att = client.parse_attendance(dashboard_html)
    if att and not args.force and not args.dry_run:
        if args.tipe == "masuk" and att.has_clocked_in:
            log.info(
                "Clock-in already recorded today | time=%s note=%s (use --force to override)",
                att.clock_in,
                att.clock_in_note,
            )
            return 0
        if args.tipe == "pulang" and not att.has_clocked_in:
            log.error("Cannot clock out before clocking in (use --force to override)")
            return 1
        if args.tipe == "pulang" and att.has_clocked_out:
            log.info(
                "Clock-out already recorded today | time=%s note=%s (use --force to override)",
                att.clock_out,
                att.clock_out_note,
            )
            return 0

    camera_id = args.camera or os.environ.get("PKL_CAMERA_ID", "1")
    coords = LocationResolver.resolve(args.lat, args.lng)
    acc_info = (
        f"accuracy=+-{coords.accuracy_m:.0f}m"
        if coords.accuracy_m is not None
        else "accuracy=n/a"
    )

    valid_choices = (
        {"y", "yes", "n", "no"} if args.foto else {"y", "yes", "r", "n", "no"}
    )
    action_label = "Finish dry-run" if args.dry_run else "Submit"
    prompt_label = (
        f"[y] {action_label} / [n] Cancel: "
        if args.foto
        else f"[y] {action_label} / [r] Retake / [n] Cancel: "
    )

    while True:
        try:
            photo_data_url, size_kb = MediaProcessor.capture_or_load(
                args.foto,
                camera_id=camera_id,
                open_preview=not args.no_preview,
            )
        except RuntimeError as exc:
            if args.yes or args.foto:
                raise
            log.warning("Camera capture failed | error=%s", exc)
            if confirm_prompt("Retry camera capture?", False):
                continue
            return 1

        log.info(
            "Payload ready | type=%s lat=%.6f lng=%.6f (%s, source=%s) photo=%.1fKB preview=%s",
            args.tipe,
            coords.lat,
            coords.lng,
            acc_info,
            coords.source,
            size_kb,
            PREVIEW_PATH.name,
        )

        if args.yes:
            break

        answer = input(prompt_label).strip().lower()
        while answer not in valid_choices:
            options_hint = "y or n" if args.foto else "y, r, or n"
            answer = input(f"Invalid input. Enter {options_hint}: ").strip().lower()

        if answer in ("y", "yes"):
            break
        if answer == "r":
            continue

        log.info("Submission cancelled by user")
        return 0

    if args.dry_run:
        log.info("Dry-run complete; skipping POST to /siswa/simpanPresensi")
        return 0

    res = client.submit_attendance(args.tipe, coords, photo_data_url)
    if res.get("status") == "success":
        log.info(
            "Attendance submitted | type=%s message=%s",
            args.tipe,
            res.get("message", "ok"),
        )
        return 0

    log.error("Attendance rejected | message=%s", res.get("message", "unknown error"))
    return 1


def cmd_jurnal_interactive(client: PklClient, args: argparse.Namespace) -> int:
    iso_date = args.date or datetime.now(WIB).strftime("%Y-%m-%d")
    print(f"Target Date : {iso_date}")
    activity = input("Kegiatan    : ").strip()
    if not activity:
        log.error("Kegiatan cannot be empty")
        return 1

    result = input("Hasil Kerja : ").strip()
    if not result:
        log.error("Hasil Kerja cannot be empty")
        return 1

    if not confirm_prompt("Submit journal entry?", args.yes):
        log.info("Submission cancelled by user")
        return 0

    res = client.save_journal(iso_date=iso_date, activity=activity, result=result)
    if res.get("status") == "success" or res.get("success"):
        log.info(
            "Journal saved | date=%s message=%s", iso_date, res.get("message", "ok")
        )
        return 0

    log.error("Journal rejected | message=%s", res.get("message", "unknown error"))
    return 1


def cmd_add(client: PklClient, args: argparse.Namespace) -> int:
    iso_date = args.date or datetime.now(WIB).strftime("%Y-%m-%d")
    res = client.save_journal(
        iso_date=iso_date, activity=args.kegiatan, result=args.hasil
    )
    if res.get("status") == "success" or res.get("success"):
        log.info(
            "Journal saved | date=%s message=%s", iso_date, res.get("message", "ok")
        )
        return 0

    log.error("Journal rejected | message=%s", res.get("message", "unknown error"))
    return 1


def cmd_list(client: PklClient, args: argparse.Namespace) -> int:
    month = args.month or datetime.now(WIB).strftime("%Y-%m")
    entries = client.list_journals(month)
    if not entries:
        print(f"No journal entries found for {month}.")
        return 0

    width = max(24, min(shutil.get_terminal_size((60, 20)).columns, 72))

    def show(label: str, value: str) -> None:
        print(
            textwrap.fill(
                value or "-",
                width=width,
                initial_indent=f"{label:<9}: ",
                subsequent_indent=" " * 11,
            )
        )

    print(f"Journals {month} ({len(entries)})")
    for item in entries:
        print("-" * width)
        show("ID", item.journal_id)
        show("Tanggal", item.date_label)
        show("Status", item.status)
        show("Kegiatan", item.activity)
        show("Hasil", item.result)
    print("-" * width)
    return 0


def cmd_edit(client: PklClient, args: argparse.Namespace) -> int:
    iso_date = args.date or datetime.now(WIB).strftime("%Y-%m-%d")
    res = client.save_journal(
        iso_date=iso_date,
        activity=args.kegiatan,
        result=args.hasil,
        journal_id=str(args.id),
    )
    if res.get("status") == "success" or res.get("success"):
        log.info(
            "Journal updated | id=%s message=%s", args.id, res.get("message", "ok")
        )
        return 0

    log.error(
        "Journal update failed | id=%s message=%s",
        args.id,
        res.get("message", "unknown"),
    )
    return 1


def cmd_delete(client: PklClient, args: argparse.Namespace) -> int:
    if not confirm_prompt(f"Delete journal ID {args.id}?", args.yes):
        log.info("Deletion cancelled by user")
        return 0

    res = client.delete_journal(str(args.id))
    if res.get("status") == "success":
        log.info(
            "Journal deleted | id=%s message=%s", args.id, res.get("message", "ok")
        )
        return 0

    log.error(
        "Journal deletion failed | id=%s message=%s",
        args.id,
        res.get("message", "unknown"),
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pkl.py",
        description="CLI client for PKL SMKN 1 Wonosobo attendance and daily journals.",
    )
    sub = parser.add_subparsers(dest="command")

    # status
    sub.add_parser("status", help="Show today's attendance status and journal count")

    # absen
    p_absen = sub.add_parser("absen", help="Submit clock-in or clock-out attendance")
    p_absen.add_argument("tipe", choices=["masuk", "pulang"], help="Attendance type")
    p_absen.add_argument(
        "--foto", help="Path to an existing selfie image (skips camera capture)"
    )
    p_absen.add_argument(
        "--camera", help="Termux camera ID (1=front, 0=back; default: 1)"
    )
    p_absen.add_argument("--lat", type=float, help="Latitude override")
    p_absen.add_argument("--lng", type=float, help="Longitude override")
    p_absen.add_argument(
        "--no-preview", action="store_true", help="Skip opening image preview"
    )
    p_absen.add_argument(
        "--dry-run",
        action="store_true",
        help="Run GPS, camera, and preview without submitting to server",
    )
    p_absen.add_argument(
        "--force", action="store_true", help="Bypass duplicate attendance check"
    )
    p_absen.add_argument(
        "-y", "--yes", action="store_true", help="Skip confirmation prompt"
    )

    # jurnal (interactive)
    p_jurnal = sub.add_parser(
        "jurnal", help="Interactive prompt to add today's journal"
    )
    p_jurnal.add_argument(
        "-d", "--date", help="Target date in YYYY-MM-DD (default: today WIB)"
    )
    p_jurnal.add_argument(
        "-y", "--yes", action="store_true", help="Skip confirmation prompt"
    )

    # add (one-liner)
    p_add = sub.add_parser("add", help="Add a journal entry non-interactively")
    p_add.add_argument("-k", "--kegiatan", required=True, help="Activity description")
    p_add.add_argument("-r", "--hasil", required=True, help="Work result / output")
    p_add.add_argument(
        "-d", "--date", help="Target date in YYYY-MM-DD (default: today WIB)"
    )

    # list
    p_list = sub.add_parser("list", help="List journal entries for a given month")
    p_list.add_argument(
        "-m", "--month", help="Month filter in YYYY-MM (default: current month)"
    )

    # edit
    p_edit = sub.add_parser("edit", help="Edit an existing journal entry by ID")
    p_edit.add_argument("id", help="Journal ID from `list` output")
    p_edit.add_argument(
        "-k", "--kegiatan", required=True, help="Updated activity description"
    )
    p_edit.add_argument("-r", "--hasil", required=True, help="Updated work result")
    p_edit.add_argument("-d", "--date", help="Date in YYYY-MM-DD (default: today WIB)")

    # delete
    p_del = sub.add_parser("delete", help="Delete a journal entry by ID")
    p_del.add_argument("id", help="Journal ID from `list` output")
    p_del.add_argument(
        "-y", "--yes", action="store_true", help="Skip confirmation prompt"
    )

    return parser


def main() -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()

    if args.command is None:
        args = parser.parse_args(["jurnal"])

    try:
        username, password = require_credentials()
        client = PklClient()
        dashboard_html = client.ensure_authenticated(username, password)

        if args.command == "status":
            return cmd_status(client, dashboard_html)
        if args.command == "absen":
            return cmd_absen(client, dashboard_html, args)
        if args.command == "jurnal":
            return cmd_jurnal_interactive(client, args)
        if args.command == "add":
            return cmd_add(client, args)
        if args.command == "list":
            return cmd_list(client, args)
        if args.command == "edit":
            return cmd_edit(client, args)
        if args.command == "delete":
            return cmd_delete(client, args)
    except (RuntimeError, FileNotFoundError, requests.RequestException) as exc:
        log.error("%s", exc)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
