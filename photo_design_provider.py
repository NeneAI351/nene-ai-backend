"""Provider adapter for editing one uploaded still image."""

import base64
import binascii
import os
import logging
import re

import httpx

from media_storage import MAX_SOURCE_IMAGE_BYTES, validate_image_bytes


logger = logging.getLogger(__name__)

class PhotoEditError(RuntimeError):
    """The provider did not return a usable edited photo."""

    def __init__(self, message, category="unknown"):
        super().__init__(message)
        self.category = category

def _classify_rejection(response):
    # Discard untrusted error text, images, prompts, account data and secrets.
    try:
        error = response.json().get("error", {})
        code = error.get("code") if isinstance(error, dict) else None
    except (ValueError, TypeError, AttributeError):
        code = None
    if isinstance(code, str) and code in {
        "moderation_blocked", "content_policy_violation", "safety_violations",
    }:
        category = "safety"
    elif isinstance(code, str) and code in {
        "invalid_image", "invalid_image_format", "invalid_image_size",
        "image_parse_error", "image_too_large",
    }:
        category = "image"
    elif response.status_code in (429, 500, 502, 503, 504):
        category = "temporary"
    elif response.status_code == 400:
        category = "rejected"
    else:
        category = "unknown"
    rid = response.headers.get("x-request-id", "")
    if not re.fullmatch(r"req_[A-Za-z0-9]{8,80}", rid):
        rid = "unavailable"
    logger.warning("Photo edit engine rejection status=%d category=%s request_id=%s",
                   response.status_code, category, rid)
    return PhotoEditError("The photo edit could not be completed.", category)



async def edit_photo(client: httpx.AsyncClient, image: bytes, prompt: str) -> bytes:
    content_type, extension = validate_image_bytes(image)
    prompt = prompt.strip()
    if not 1 <= len(prompt) <= 2000:
        raise ValueError("Describe your photo edit in 1 to 2,000 characters.")

    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    model = os.getenv("NENE_PHOTO_EDIT_MODEL", "").strip()
    if not api_key or not model:
        raise PhotoEditError("Photo editing is unavailable.")
    try:
        response = await client.post(
            "https://api.openai.com/v1/images/edits",
            headers={"Authorization": f"Bearer {api_key}"},
            data={
                "model": model,
                "prompt": prompt,
                "n": "1",
                "quality": "medium",
                "output_format": "webp",
            },
            files={"image[]": (f"photo.{extension}", image, content_type)},
            timeout=120,
            follow_redirects=False,
        )
        if response.is_error:
            raise _classify_rejection(response)
        response.raise_for_status()
        encoded = response.json()["data"][0]["b64_json"]
        if len(encoded) > 4 * ((MAX_SOURCE_IMAGE_BYTES + 2) // 3):
            raise ValueError("Edited image exceeds storage limit.")
        result = base64.b64decode(encoded, validate=True)
        result_type, _ = validate_image_bytes(result)
        if result_type != "image/webp":
            raise ValueError("Unexpected edited image format.")
        return result
    except httpx.TimeoutException:
        logger.warning("Photo edit engine timed out")
        raise PhotoEditError("The photo edit could not be completed.", "temporary") from None
    except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, binascii.Error):
        # Never include provider bodies, credentials, or submitted prompts in errors.
        raise PhotoEditError("The photo edit could not be completed.") from None
