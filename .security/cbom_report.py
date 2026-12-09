#!/usr/bin/env python3
"""Informe CBOM + postura post-cuántica y subida a DefectDojo.

Lo invoca el workflow de seguridad justo después del paso de SonarQube. El
plugin `sonar-cryptography` (SonarQube plugin key `crypto`) escribe `cbom.json`
en el directorio donde corre el scanner al terminar el análisis, siempre que el
quality profile del lenguaje tenga activa la regla "Cryptographic Inventory
(CBOM)". En este servidor los perfiles por defecto (py/java/cs) son
"Thempra CBOM", que la incluye.

Qué hace este script:
  1. Localiza `cbom.json` bajo el repo. Si no existe, termina en verde: hay
     repos sin lenguajes soportados (Go, Dart, JS) o análisis omitidos.
  2. Clasifica cada activo criptográfico por riesgo cuántico (NIST IR 8547 /
     CNSA 2.0): roto, vulnerable a Shor, debilitado por Grover, seguro.
  3. Emite anotaciones ::warning con los hallazgos (visibles en la UI del run).
  4. Sube el CBOM a DefectDojo como "CycloneDX Scan" con test_title "CBOM",
     de modo que el inventario queda versionado junto al resto de hallazgos.
  5. Corta el job sólo si CBOM_ENFORCE=true y hay activos vulnerables.

Variables: DOJO_URL, DOJO_API_TOKEN, PROJECT_KEY (nombre del producto en Dojo),
COMMIT_SHA (opt), CBOM_ENFORCE ('true' para cortar).

Salida: exit 0 siempre, salvo CBOM_ENFORCE=true con hallazgos vulnerables.
"""
import json
import os
import sys
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PRODUCT = (
    os.environ.get("PROJECT_KEY")
    or os.environ.get("FORGEJO_REPOSITORY")
    or "unknown"
).split("/")[-1]
COMMIT = os.environ.get("COMMIT_SHA", "")
DOJO = os.environ.get("DOJO_URL", "").rstrip("/")
TOKEN = os.environ.get("DOJO_API_TOKEN", "")
ENFORCE = os.environ.get("CBOM_ENFORCE", "false").lower() in ("1", "true", "yes")
SCAN_TYPE = "CycloneDX Scan"
TEST_TITLE = "CBOM"

# --- Clasificación por riesgo cuántico -------------------------------------
# Shor rompe la criptografía de clave pública (RSA/ECC/DH/DSA): migrar a PQC.
# Grover debilita simétricos a la mitad de bits efectivos: 128 -> 64 bits.
BROKEN = {"md2", "md4", "md5", "sha-1", "sha1", "des", "3des", "rc2", "rc4", "blowfish"}
SHOR = ("rsa", "ec-", "ecdsa", "ecdh", "ed25519", "ed448", "x25519", "x448", "dh", "dsa", "elgamal")
GROVER_WEAK = {"aes-128", "aes128", "chacha20", "hmac-sha1", "sha-224"}


def classify(name, props):
    """Devuelve (nivel, motivo) con nivel en broken|shor|grover|ok."""
    low = (name or "").lower()
    prim = (props.get("primitive") or "").lower()
    bits = str(props.get("parameterSetIdentifier") or "")
    curves = (props.get("curve") or "").lower()
    alg = props.get("assetType") == "algorithm"

    if not alg:  # material criptográfico (claves, certificados, secretos)
        return "ok", "material"
    if any(b in low for b in BROKEN):
        return "broken", "roto"
    if prim in ("pke", "keyagreement", "signature", "keyexchange", "kem") or any(
        s in low for s in SHOR
    ) or curves:
        return "shor", "Shor"
    if any(g in low for g in GROVER_WEAK) or (prim == "ae" and bits in ("128", "112")):
        return "grover", "Grover"
    return "ok", "seguro"


LEVEL_RANK = {"broken": 3, "shor": 2, "grover": 1, "ok": 0}
LEVEL_TXT = {
    "broken": "ROTO",
    "shor": "VULNERABLE A SHOR",
    "grover": "DEBILITADO POR GROVER",
    "ok": "ACEPTABLE",
}


def find_cbom(ws):
    cands = [p for p in ws.rglob("cbom*.json") if p.stat().st_size > 64]
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in cands:
        try:
            doc = json.loads(p.read_text())
        except Exception:
            continue
        if isinstance(doc, dict) and doc.get("bomFormat") == "CycloneDX":
            return p, doc
    return None, None


def api(method, path, body=None, multipart=None):
    url = f"{DOJO}/api/v2{path}"
    headers = {"Authorization": f"Token {TOKEN}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif multipart:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in multipart.items():
            if isinstance(v, tuple):
                fname, content = v
                parts.append(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                    f'filename="{fname}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
                    + content
                    + b"\r\n"
                )
            else:
                parts.append(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                )
        parts.append(f"--{boundary}--\r\n".encode())
        data = b"".join(parts)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with urlopen(req, timeout=120) as r:
            txt = r.read().decode()
            return r.status, json.loads(txt) if txt else {}
    except HTTPError as e:
        return e.code, e.read().decode()[:400]


def upload(path, doc):
    """Reimport del CBOM en el engagement 'CI' del producto."""
    if not (DOJO and TOKEN):
        print("- sin DOJO_URL/DOJO_API_TOKEN — no se sube el CBOM")
        return False
    multipart = {
        "file": ("cbom.json", path.read_bytes()),
        "engagement_name": "CI",
        "product_name": PRODUCT,
        "test_title": TEST_TITLE,
        "scan_type": SCAN_TYPE,
        "name": "CBOM cbom.json",
        "active": "true",
        "verified": "false",
        "close_old_findings": "true",
        "auto_create_context": "true",
        "create_finding_groups_for_all_findings": "true",
    }
    if COMMIT:
        multipart["commit_hash"] = COMMIT
    st, d = api("POST", "/reimport-scan/", multipart=multipart)
    if st in (200, 201):
        print(f"  ✓ CBOM subido a DefectDojo (test_id={d.get('test_id')})")
        return True
    print(f"  ✗ DefectDojo rechazó el CBOM: {st} {d}")
    return False


def main():
    ws = Path(".")
    path, doc = find_cbom(ws)
    if path is None:
        print("Sin CBOM: el análisis no generó inventario (lenguaje no soportado "
              "por el plugin o paso de Sonar omitido). Nada que hacer.")
        return 0

    comps = [c for c in doc.get("components", []) if isinstance(c, dict)]
    rows = []
    for c in comps:
        props = c.get("cryptoProperties") or {}
        alg = props.get("algorithmProperties") or props.get("relatedCryptoMaterialProperties") or {}
        level, why = classify(c.get("name", ""), {**alg, "assetType": props.get("assetType")})
        occ = (c.get("evidence") or {}).get("occurrences") or [{}]
        loc = occ[0].get("location", "?")
        line = occ[0].get("line", "?")
        rows.append((LEVEL_RANK[level], level, c.get("name", "?"), why, loc, line))

    rows.sort(reverse=True)
    counts = {k: sum(1 for r in rows if r[1] == k) for k in LEVEL_RANK}
    worst = max([r[0] for r in rows], default=0)

    print("========== CBOM (inventario criptográfico) ==========")
    print(f"fichero: {path}")
    print(f"activos: {len(rows)}  |  roto={counts['broken']}  "
          f"shor={counts['shor']}  grover={counts['grover']}  ok={counts['ok']}")
    for _, level, name, why, loc, line in rows:
        print(f"  [{LEVEL_TXT[level]:<26}] {name[:44]:<44} {why:<8} {loc}:{line}")

    # Anotaciones en la UI del run (máx. 10 para no inundar el log).
    for _, level, name, why, loc, line in [r for r in rows if r[0] > 0][:10]:
        print(f"::warning file={loc},line={line}::{name} — {LEVEL_TXT[level]} ({why})")

    if worst >= 2:
        print("::warning::Hay criptografía de clave pública rota por Shor: planificar "
              "migración PQC (ML-KEM/ML-DSA). Ver CBOM en DefectDojo.")

    upload(path, doc)

    if ENFORCE and worst >= 2:
        print("::error::CBOM_ENFORCE=true y hay activos vulnerables a Shor — gate CBOM en rojo")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
