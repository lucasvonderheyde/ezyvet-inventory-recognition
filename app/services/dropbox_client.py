import json
import urllib.error
import urllib.request
from pathlib import Path


class DropboxUploadError(Exception):
    pass


class DropboxClient:
    def __init__(self, access_token: str, upload_folder: str):
        self.access_token = access_token.strip()
        self.upload_folder = upload_folder.rstrip("/") or "/"

    def is_configured(self) -> bool:
        return bool(self.access_token)

    def upload_file(self, local_path: str, destination_name: str) -> str:
        if not self.is_configured():
            raise DropboxUploadError("DROPBOX_ACCESS_TOKEN is not configured.")

        path = Path(local_path)
        if not path.exists():
            raise DropboxUploadError(f"Local file not found: {local_path}")

        dropbox_path = f"{self.upload_folder}/{destination_name}".replace("//", "/")
        endpoint = "https://content.dropboxapi.com/2/files/upload"
        args = {
            "path": dropbox_path,
            "mode": "add",
            "autorename": True,
            "mute": False,
            "strict_conflict": False,
        }
        body = path.read_bytes()
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self.access_token}",
                "Dropbox-API-Arg": json.dumps(args),
                "Content-Type": "application/octet-stream",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", errors="ignore")
            raise DropboxUploadError(f"Dropbox upload failed ({exc.code}): {details}") from exc
        except urllib.error.URLError as exc:
            raise DropboxUploadError(f"Dropbox upload failed: {exc.reason}") from exc

        return payload.get("path_display") or payload.get("path_lower") or dropbox_path
