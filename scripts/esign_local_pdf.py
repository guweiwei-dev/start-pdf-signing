#!/usr/bin/env python3
"""Start an e-sign flow from a local PDF.

Stdout is JSON. Stderr is diagnostics. No interactive input.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


SANDBOX_BASE_URL = "https://smlopenapi.esign.cn"
MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
NAME_LABEL_RE = re.compile(
    r"(?:signer|party|name|signed by|authorized by|recipient|甲方|乙方|签署方|签约方|姓名)[:：\s]+([A-Za-z][A-Za-z .'-]{1,60}?|[\u4e00-\u9fff·]{2,20})(?=\s*(?:mobile|phone|tel|subject|手机号|电话|主体|[,.;，。；]|\n|$))",
    re.IGNORECASE,
)


class SkillError(Exception):
    def __init__(self, message: str, *, stage: str, code: int = 1, details: Any = None):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.details = details


def emit(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def diag(message: str) -> None:
    print(message, file=sys.stderr)


def load_json(value: Optional[str], *, label: str) -> Any:
    if not value:
        return None
    source = value
    if value.startswith("@"):
        path = Path(value[1:]).expanduser()
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SkillError(f"Cannot read {label} file: {path}", stage="input", code=2, details=str(exc))
    try:
        return json.loads(source)
    except json.JSONDecodeError as exc:
        raise SkillError(f"Invalid JSON for {label}: {exc}", stage="input", code=2)


def validate_pdf(pdf_path: Path) -> Tuple[bytes, Dict[str, Any]]:
    if not pdf_path.exists():
        raise SkillError("PDF file does not exist", stage="validate_pdf", code=2, details=str(pdf_path))
    if not pdf_path.is_file():
        raise SkillError("PDF path is not a file", stage="validate_pdf", code=2, details=str(pdf_path))
    if pdf_path.suffix.lower() != ".pdf":
        raise SkillError("File extension is not .pdf", stage="validate_pdf", code=2, details=str(pdf_path))
    try:
        data = pdf_path.read_bytes()
    except OSError as exc:
        raise SkillError("Cannot read PDF file", stage="validate_pdf", code=2, details=str(exc))
    if not data.startswith(b"%PDF-"):
        raise SkillError("File does not start with a PDF header", stage="validate_pdf", code=2, details=str(pdf_path))
    md5_raw = hashlib.md5(data).digest()
    metadata = {
        "path": str(pdf_path),
        "fileName": pdf_path.name,
        "fileSize": len(data),
        "contentType": mimetypes.guess_type(pdf_path.name)[0] or "application/pdf",
        "contentMd5": base64.b64encode(md5_raw).decode("ascii"),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    return data, metadata


def extract_pdf_text(pdf_path: Path, data: bytes) -> Dict[str, Any]:
    methods: List[str] = []
    text_parts: List[str] = []
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(pdf_path))
        for page in reader.pages:
            text_parts.append(page.extract_text() or "")
        methods.append("pypdf")
    except Exception as first_exc:
        try:
            from PyPDF2 import PdfReader  # type: ignore

            reader = PdfReader(str(pdf_path))
            for page in reader.pages:
                text_parts.append(page.extract_text() or "")
            methods.append("PyPDF2")
        except Exception as second_exc:
            decoded = data.decode("utf-8", errors="ignore")
            text_parts.append(decoded)
            methods.append("utf8-fallback")
            diag(f"PDF text extraction used fallback: {type(first_exc).__name__}, {type(second_exc).__name__}")
    text = "\n".join(part for part in text_parts if part).strip()
    return {"method": methods[-1] if methods else "none", "text": text, "char_count": len(text)}


def detect_candidates(text: str) -> List[Dict[str, Any]]:
    phones = MOBILE_RE.findall(text or "")
    names = [match.group(1).strip() for match in NAME_LABEL_RE.finditer(text or "")]
    candidates: List[Dict[str, Any]] = []
    max_len = max(len(phones), len(names))
    for idx in range(max_len):
        candidate: Dict[str, Any] = {
            "needs_user_confirmation": True,
            "confidence": "low",
            "source": "pdf_text_regex",
        }
        if idx < len(names):
            candidate["name"] = names[idx]
        if idx < len(phones):
            candidate["mobile"] = phones[idx]
        candidate["subject_type"] = "organization" if re.search(r"company|corp|ltd|inc|公司|企业|统一社会信用代码", text or "", re.I) else "personal"
        candidates.append(candidate)
    return candidates


def validate_signers(signers: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    missing: List[Dict[str, Any]] = []
    normalized: List[Dict[str, Any]] = []
    if signers is None:
        return [], [{"field": "signers", "reason": "signers-json is required"}]
    if not isinstance(signers, list) or not signers:
        return [], [{"field": "signers", "reason": "must be a non-empty JSON array"}]
    for index, signer in enumerate(signers):
        if not isinstance(signer, dict):
            missing.append({"field": f"signers[{index}]", "reason": "must be an object"})
            continue
        subject_type = signer.get("subject_type")
        if subject_type not in ("personal", "organization"):
            missing.append({"field": f"signers[{index}].subject_type", "reason": "must be personal or organization"})
        if subject_type == "personal":
            for field in ("name", "mobile"):
                if not signer.get(field):
                    missing.append({"field": f"signers[{index}].{field}", "reason": "required for personal signer"})
            if signer.get("mobile") and not MOBILE_RE.fullmatch(str(signer["mobile"])):
                missing.append({"field": f"signers[{index}].mobile", "reason": "invalid mainland China mobile number"})
        if subject_type == "organization":
            for field in ("org_name", "operator_name", "operator_mobile"):
                if not signer.get(field):
                    missing.append({"field": f"signers[{index}].{field}", "reason": "required for organization signer"})
            if signer.get("operator_mobile") and not MOBILE_RE.fullmatch(str(signer["operator_mobile"])):
                missing.append({"field": f"signers[{index}].operator_mobile", "reason": "invalid mainland China mobile number"})
        out = dict(signer)
        out.setdefault("sign_order", index + 1)
        normalized.append(out)
    return normalized, missing


def validate_sign_field(sign_field: Any) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    if sign_field is None:
        return None, [{"field": "sign_field", "reason": "sign-field-json is required before live signing"}]
    if not isinstance(sign_field, dict):
        return None, [{"field": "sign_field", "reason": "must be a JSON object"}]
    required = ("positionPage", "positionX", "positionY")
    missing = [{"field": f"sign_field.{field}", "reason": "required"} for field in required if field not in sign_field]
    if missing:
        return None, missing
    out = dict(sign_field)
    out.setdefault("signFieldStyle", 1)
    return out, []


def build_flow_payload(file_id: str, pdf_meta: Dict[str, Any], signers: List[Dict[str, Any]], sign_field: Dict[str, Any], flow_title: str) -> Dict[str, Any]:
    signer_payloads: List[Dict[str, Any]] = []
    for signer in signers:
        field_config = {
            "fileId": file_id,
            "signOrder": signer.get("sign_order", 1),
            "normalSignFieldConfig": {
                "autoSign": False,
                "signFieldStyle": sign_field.get("signFieldStyle", 1),
                "signFieldPosition": {
                    "positionPage": str(sign_field["positionPage"]),
                    "positionX": sign_field["positionX"],
                    "positionY": sign_field["positionY"],
                },
            },
        }
        if signer["subject_type"] == "personal":
            signer_payloads.append(
                {
                    "signerType": 0,
                    "psnSignerInfo": {
                        "psnName": signer["name"],
                        "psnAccount": {"accountMobile": signer["mobile"]},
                    },
                    "signFields": [field_config],
                }
            )
        else:
            signer_payloads.append(
                {
                    "signerType": 1,
                    "orgSignerInfo": {
                        "orgName": signer["org_name"],
                        "transactorInfo": {
                            "psnName": signer["operator_name"],
                            "psnAccount": {"accountMobile": signer["operator_mobile"]},
                        },
                    },
                    "signFields": [field_config],
                }
            )
    return {
        "signFlowConfig": {
            "signFlowTitle": flow_title,
            "autoStart": True,
            "autoFinish": True,
            "noticeConfig": {"noticeTypes": "1"},
        },
        "docs": [{"fileId": file_id, "fileName": pdf_meta["fileName"]}],
        "signers": signer_payloads,
    }


def signer_identity_for_url(signer: Dict[str, Any]) -> Dict[str, Any]:
    if signer["subject_type"] == "personal":
        return {
            "signerType": 0,
            "psnSignerInfo": {
                "psnName": signer["name"],
                "psnAccount": {"accountMobile": signer["mobile"]},
            },
        }
    return {
        "signerType": 1,
        "orgSignerInfo": {
            "orgName": signer["org_name"],
            "transactorInfo": {
                "psnName": signer["operator_name"],
                "psnAccount": {"accountMobile": signer["operator_mobile"]},
            },
        },
    }


def http_json(method: str, url: str, headers: Dict[str, str], body: Optional[Dict[str, Any]] = None, timeout: int = 30) -> Dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url=url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise SkillError(f"HTTP {exc.code} for {url}", stage="api", code=3, details=raw[:1000])
    except urllib.error.URLError as exc:
        raise SkillError(f"Network error for {url}", stage="api", code=3, details=str(exc))
    except json.JSONDecodeError as exc:
        raise SkillError(f"Invalid JSON response for {url}", stage="api", code=3, details=str(exc))


def extract_data(response: Dict[str, Any]) -> Dict[str, Any]:
    code = response.get("code")
    if code not in (None, 0, "0"):
        raise SkillError("API returned non-success code", stage="api", code=3, details=response)
    data = response.get("data")
    return data if isinstance(data, dict) else response


def get_access_token(base_url: str, app_id: str, app_secret: str) -> str:
    query = urllib.parse.urlencode({"appId": app_id, "secret": app_secret, "grantType": "client_credentials"})
    url = f"{base_url.rstrip('/')}/v1/oauth2/access_token?{query}"
    response = http_json("GET", url, {"Accept": "application/json"})
    data = extract_data(response)
    token = data.get("token") or data.get("accessToken") or data.get("access_token")
    if not token:
        raise SkillError("Token response did not include a token", stage="get_token", code=3, details=response)
    return str(token)


def authed_headers(app_id: str, token: str) -> Dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Tsign-Open-App-Id": app_id,
        "X-Tsign-Open-Token": token,
    }


def live_run(args: argparse.Namespace, pdf_data: bytes, pdf_meta: Dict[str, Any], signers: List[Dict[str, Any]], sign_field: Dict[str, Any], flow_title: str) -> Dict[str, Any]:
    if args.confirm_live != "START_SIGNING":
        raise SkillError("Live mode requires --confirm-live START_SIGNING", stage="confirm_live", code=2)
    app_id = args.app_id or os.environ.get("ESIGN_APP_ID")
    app_secret = args.app_secret or os.environ.get("ESIGN_APP_SECRET")
    if not app_id or not app_secret:
        raise SkillError("Live mode requires ESIGN_APP_ID and ESIGN_APP_SECRET", stage="credentials", code=2)
    base_url = args.base_url.rstrip("/")
    token = get_access_token(base_url, app_id, app_secret)
    headers = authed_headers(app_id, token)

    upload_request = {
        "fileName": pdf_meta["fileName"],
        "fileSize": pdf_meta["fileSize"],
        "contentType": pdf_meta["contentType"],
        "contentMd5": pdf_meta["contentMd5"],
    }
    upload_url_resp = http_json("POST", f"{base_url}/v3/files/file-upload-url", headers, upload_request)
    upload_data = extract_data(upload_url_resp)
    file_id = upload_data.get("fileId")
    upload_url = upload_data.get("fileUploadUrl") or upload_data.get("uploadUrl")
    if not file_id or not upload_url:
        raise SkillError("Upload URL response missing fileId or fileUploadUrl", stage="get_upload_url", code=3, details=upload_url_resp)

    put_req = urllib.request.Request(
        url=str(upload_url),
        data=pdf_data,
        method="PUT",
        headers={"Content-Type": pdf_meta["contentType"], "Content-MD5": pdf_meta["contentMd5"]},
    )
    try:
        with urllib.request.urlopen(put_req, timeout=60) as response:
            upload_status = response.status
            response.read()
    except urllib.error.HTTPError as exc:
        raise SkillError("File upload failed", stage="upload_file", code=3, details=f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:1000]}")
    except urllib.error.URLError as exc:
        raise SkillError("File upload network error", stage="upload_file", code=3, details=str(exc))

    flow_payload = build_flow_payload(str(file_id), pdf_meta, signers, sign_field, flow_title)
    flow_resp = http_json("POST", f"{base_url}/v3/sign-flow/create-by-file", headers, flow_payload)
    flow_data = extract_data(flow_resp)
    flow_id = flow_data.get("signFlowId") or flow_data.get("flowId")
    if not flow_id:
        raise SkillError("Create-flow response missing signFlowId", stage="create_sign_flow", code=3, details=flow_resp)

    signer_results: List[Dict[str, Any]] = []
    for signer in signers:
        body = signer_identity_for_url(signer)
        body["clientType"] = "H5"
        sign_url_resp = http_json("POST", f"{base_url}/v3/sign-flow/{flow_id}/sign-url", headers, body)
        sign_url_data = extract_data(sign_url_resp)
        sign_url = sign_url_data.get("signUrl") or sign_url_data.get("url") or sign_url_data.get("shortUrl")
        if not sign_url:
            raise SkillError("Sign-url response missing signUrl", stage="get_sign_url", code=3, details=sign_url_resp)
        signer_results.append(public_signer_result(signer, sign_url=str(sign_url)))

    return {
        "status": "ok",
        "mode": "live",
        "pdf": pdf_meta["fileName"],
        "fileId": file_id,
        "signFlowId": flow_id,
        "uploadStatus": upload_status,
        "signers": signer_results,
    }


def public_signer_result(signer: Dict[str, Any], *, sign_url: Optional[str] = None) -> Dict[str, Any]:
    if signer["subject_type"] == "personal":
        result = {"name": signer["name"], "mobile": signer["mobile"], "subject_type": "personal"}
    else:
        result = {
            "org_name": signer["org_name"],
            "operator_name": signer["operator_name"],
            "operator_mobile": signer["operator_mobile"],
            "subject_type": "organization",
        }
    if sign_url:
        result["signUrl"] = sign_url
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate a local PDF and start an e-sign flow.")
    parser.add_argument("--pdf", required=True, help="Absolute or relative path to a local .pdf file.")
    parser.add_argument("--signers-json", help="JSON array of signer objects, or @path/to/signers.json.")
    parser.add_argument("--sign-field-json", help="JSON signing field object, or @path/to/sign_field.json.")
    parser.add_argument("--flow-title", help="Signing flow title. Defaults to '<pdf name> signing <epoch>'.")
    parser.add_argument("--mode", choices=("dry-run", "live"), default="dry-run", help="dry-run validates and previews; live calls eSign APIs.")
    parser.add_argument("--base-url", default=os.environ.get("ESIGN_BASE_URL", SANDBOX_BASE_URL), help="eSign API base URL. Defaults to sandbox.")
    parser.add_argument("--app-id", help="eSign App ID. Prefer ESIGN_APP_ID.")
    parser.add_argument("--app-secret", help="eSign App Secret. Prefer ESIGN_APP_SECRET.")
    parser.add_argument("--confirm-live", help="Required value START_SIGNING for --mode live.")
    parser.add_argument("--include-text-preview", action="store_true", help="Include first 500 extracted characters in stdout for debugging.")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        pdf_path = Path(args.pdf).expanduser().resolve()
        pdf_data, pdf_meta = validate_pdf(pdf_path)
        extraction = extract_pdf_text(pdf_path, pdf_data)
        candidates = detect_candidates(extraction["text"])
        signers_raw = load_json(args.signers_json, label="signers-json")
        sign_field_raw = load_json(args.sign_field_json, label="sign-field-json")
        signers, signer_missing = validate_signers(signers_raw)
        sign_field, sign_field_missing = validate_sign_field(sign_field_raw)
        flow_title = args.flow_title or f"{pdf_meta['fileName']} signing {int(time.time())}"
        missing = signer_missing + sign_field_missing
        base_payload: Dict[str, Any] = {
            "status": "requires_input" if missing else "ok",
            "mode": args.mode,
            "stage": "validate_input",
            "pdf": pdf_meta,
            "extraction": {
                "method": extraction["method"],
                "char_count": extraction["char_count"],
                "candidate_signers": candidates,
            },
            "missing": missing,
        }
        if args.include_text_preview:
            base_payload["extraction"]["text_preview"] = extraction["text"][:500]
        if missing:
            emit(base_payload)
            return 2
        assert sign_field is not None
        request_preview = {
            "file_upload_url_request": {
                "fileName": pdf_meta["fileName"],
                "fileSize": pdf_meta["fileSize"],
                "contentType": pdf_meta["contentType"],
                "contentMd5": pdf_meta["contentMd5"],
            },
            "create_sign_flow_request": build_flow_payload("FILE_ID_FROM_UPLOAD", pdf_meta, signers, sign_field, flow_title),
        }
        if args.mode == "dry-run":
            emit(
                {
                    **base_payload,
                    "status": "ok",
                    "stage": "dry_run_complete",
                    "flowTitle": flow_title,
                    "request_preview": request_preview,
                    "signers": [public_signer_result(signer) for signer in signers],
                    "next_step": "Ask the user to confirm all signer data and signing positions before running live mode.",
                }
            )
            return 0
        result = live_run(args, pdf_data, pdf_meta, signers, sign_field, flow_title)
        emit(result)
        return 0
    except SkillError as exc:
        diag(f"{exc.stage}: {exc}")
        emit({"status": "error" if exc.code != 2 else "requires_input", "stage": exc.stage, "message": str(exc), "details": exc.details})
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
